import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import DOMPurify from 'dompurify'
import File from 'lucide-react/dist/esm/icons/file.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import FolderPlus from 'lucide-react/dist/esm/icons/folder-plus.mjs'
import GitBranch from 'lucide-react/dist/esm/icons/git-branch.mjs'
import Pencil from 'lucide-react/dist/esm/icons/pencil.mjs'
import Download from 'lucide-react/dist/esm/icons/download.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import Search from 'lucide-react/dist/esm/icons/search.mjs'
import Upload from 'lucide-react/dist/esm/icons/upload.mjs'
import Button from '../ui/Button.jsx'
import ProjectChangeTree, { ChangeLineCounts, ProjectFileDiff } from './ProjectChangeDiff.jsx'
import { useDiffLayout } from './DiffLayout.jsx'
import ProjectFileTree, { CODE_EXTS, ProjectNameRow, extensionOf } from './ProjectFileTree.jsx'
import { useProjectFileIndex } from './ProjectSearch.jsx'
import { api, jsonOrThrow } from '../../api/client.js'
import {
  keepProjectVersion, projectDocumentToken, projectDocumentUrl, renewProjectDocumentToken, saveHeldTyping,
  writeProjectFile,
} from '../../api/projectFiles.js'
import { mergeText } from '../../lib/textMerge.js'
import { beginSave, openSaves, saveFailure, saveStatus, saveTypedText, takeInNewerText, textRevision } from '../../lib/projectTextSave.js'
import { saveDraftCopy } from '../../lib/draftCopy.js'
import { heldTyping } from '../../lib/heldTyping.js'
import { forgetLeftTyping, typingCopies } from '../../lib/typingCopies.js'
import { peerColor } from '../../lib/peerColor.js'
import { BackLink } from './BackLink.jsx'
import CodeEditor, { loadCodeEditor } from './CodeEditor.jsx'
import KeptTyping from './KeptTyping.jsx'
import { assembleProjectHtmlPreview } from '../../lib/projectPreview.js'
import { refreshSourceViews } from '../../lib/projectArtifacts.js'
import { projectQueries } from '../../hooks/queries.js'
import { lineNumbersFor, windowedCode } from '../../lib/codeWindow.js'
import {
  addProjectCsvColumn,
  addProjectCsvRow,
  parseProjectCsv,
  serializeProjectCsv,
  updateProjectCsvCell,
} from '../../lib/projectFormats.js'
import {
  gitChangeCount,
  gitIdentityLabel,
  onlyUntrackedSharedFiles,
} from '../../lib/projectGit.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import {
  ancestorFolders,
  filterEntries,
  folderAfterToggle,
  isAtOrUnder,
  joinPath,
  movedPath,
  parentPath,
} from '../../lib/projectFinderNav.js'
import {
  PROJECT_CHANGES_ACTIVE_MS,
  nextProjectChangesDelay,
} from '../../lib/projectChangeCadence.js'
import ProjectMarkdown from './ProjectMarkdown.jsx'
import ProjectPdfPreview, { PdfPages, usePdfView } from './ProjectPdfPreview.jsx'
import ProjectToolbar, { ToolbarActions, ToolbarButton } from './ProjectToolbar.jsx'
import ImageLightbox from '../ChatView/markdown/ImageLightbox.jsx'
import PanePortal from '../ui/PanePortal.jsx'
import ProjectPreviewFrame from './ProjectPreviewFrame.jsx'
import { highlightCode } from '../ChatView/markdown/highlight.js'
import { saveBlobAs } from '../../lib/saveFile.js'
import useMenuKeys from './useMenuKeys.js'
import usePopoverDismiss from './usePopoverDismiss.js'
import './Projects.css'
import './ProjectSourceEditor.css'
import { dpx } from '../../lib/desktopDensity.js'
import { confirmDialog } from '../../lib/confirmDialog.js'

// A scan that settles inside this window swaps content with no spinner at all —
// only a genuinely slow read surfaces the indicator (deepseek-harness pattern).
const SLOW_SCAN_DELAY_MS = 300
// Typing saves itself once the typist pauses this long; the slower work a save
// starts (change status, rebuilding outputs) waits for a longer pause so it
// does not run on every burst of keystrokes.
const AUTOSAVE_MS = 700
// How often a save that couldn't reach Möbius tries again while online.
const OFFLINE_RETRY_MS = 15_000
const AFTER_SAVE_MS = 2_500
// Highlighting/rendering the whole of a very large file janks the tab; window it
// to the head and offer Download for the rest (Möbius users pay their own CPU).
const WINDOW_CHARS = 200_000
// Edit is offered up to the size people can type in together
// (text_sessions.MAX_SESSION_BYTES). An editor already open never closes
// because its file grows.
const EDIT_CHARS = 2 * 1024 * 1024

const HLJS_LANG = {
  js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript',
  ts: 'typescript', tsx: 'typescript', py: 'python', sh: 'bash', bash: 'bash',
  yml: 'yaml', jsonl: 'json', ndjson: 'json', ipynb: 'json', html: 'xml', htm: 'xml', svg: 'xml', json: 'json', css: 'css',
  sql: 'sql',
}

// Matches the `project-finder (min-width: 680px)` container query that shows
// the side pane beside the file list.
const FINDER_WIDE_MIN_PX = 680

// The Finder: a project's file tree and the file it shows. Inside a project
// the tree is in the project's sidebar and each open file is one of the
// project's tabs. On a page of its own it is the tree (mobile) or the tree
// beside the file (desktop, container-query driven); showing a file opens one
// history entry, so the browser Back button returns to the tree in-tab.
export default function ProjectFinder({
  projectId,
  projectName,
  artifactTypes,
  excludedBuilders = [],
  sourceDescription,
  onBuildFile,
  onSourceChanged,
  overview,
  fileSource,
  // A one-shot request to open a file in the editor; the Finder reports it
  // handled so a later remount does not replay it.
  requestedFile,
  onRequestedFileHandled,
  entryFile,
  onEntryFileHandled,
  onOpenGit,
  // Inside a project (ProjectWorkspace) the open file is the project's tab in
  // front: `file` is its path (null while another tab is in front),
  // `onOpenFile(path)` opens or shows a file's tab, `openFiles` lists the file
  // tabs, and the explorer draws into the project's sidebar (`explorerNode`,
  // with Add, or the totals of Changes, in its title row: `explorerAsideNode`).
  // Moves, deletes and unsaved edits are reported so the tabs follow them.
  // Without `onOpenFile` the Finder is a page of its own: the tree beside the
  // one file it shows (a shared project, an app's source).
  file = null,
  onOpenFile = null,
  openFiles = null,
  explorerNode = null,
  explorerAsideNode = null,
  onFilesMoved,
  onFilesRemoved,
  onUnsavedChange,
  // Set to a function that lets go of a file's unsaved typing, for a tab
  // closed without saving.
  discardTypingRef = null,
  // Inside a project, which level the sidebar shows: the tree ('files') or
  // the project's changes ('changes').
  explorerView = 'files',
  // The versions Möbius saves of the project by itself (ProjectHistory), when
  // it does: they are the Changes level then, and a Git repository the project
  // has of its own adds only what it has not committed yet.
  versions = null,
}) {
  const inProject = !!onOpenFile
  // The bar's place for a PDF's page buttons.
  const pdfView = usePdfView()
  const queryClient = useQueryClient()
  const source = useMemo(() => fileSource || ({
    id: String(projectId),
    readOnly: false,
    liveSync: true,
    filesKey: nextPath => ['projects', 'files', projectId, nextPath],
    gitStatusKey: () => ['projects', 'git', projectId, 'status'],
    gitDiffKey: nextPath => ['projects', 'git', projectId, 'diff', nextPath],
    files: (nextPath, options) => api.projects.files(projectId, nextPath, options),
    gitStatus: options => api.projects.gitStatus(projectId, options),
    gitDiff: (nextPath, options) => api.projects.gitDiff(projectId, nextPath, options),
    commitGit: payload => api.projects.commitGit(projectId, payload),
    discardGit: paths => api.projects.discardChanges(projectId, paths),
    readFile: (nextPath, options) => api.projects.readFile(projectId, nextPath, options),
    changes: (after, options) => api.projects.changes(projectId, after, options),
    claimWork: payload => api.projects.claimWork(projectId, payload),
    releaseWork: () => api.projects.releaseWork(projectId),
    writeFile: (nextPath, content, expectedRevision, options) => (
      writeProjectFile(projectId, nextPath, content, expectedRevision, options)
    ),
    keepVersion: (revision, text) => keepProjectVersion(projectId, revision, text),
    // Co-editing of a shared project's text files (lib/liveDocument.js).
    documentUrl: projectDocumentUrl(projectId),
    // Only the owner's own files: collaborators wait for room, or for her.
    saveHeld: nextPath => saveHeldTyping(projectId, nextPath),
    writeBytes: (nextPath, bytes, expectedRevision) => (
      api.projects.writeBytes(projectId, nextPath, bytes, expectedRevision)
    ),
    createFolder: nextPath => api.projects.createFolder(projectId, nextPath),
    deleteFile: nextPath => api.projects.deleteFile(projectId, nextPath),
    move: payload => api.projects.move(projectId, payload),
    invalidate: client => Promise.all([
      client.invalidateQueries({ queryKey: ['projects', 'files', projectId] }),
      client.invalidateQueries({ queryKey: ['projects', 'git', projectId] }),
    ]),
  }), [fileSource, projectId])
  const readOnly = !!source.readOnly

  // ── The file shown, open folders, and the folder new files go into ───────
  const [ownSelected, setOwnSelected] = useState(null)
  const selected = inProject ? file : ownSelected
  const [expanded, setExpanded] = useState(() => new Set())
  const [folder, setFolder] = useState('')
  // Unsaved edits of files not shown right now: { [path]: { content, baseline, revision } }.
  const draftsRef = useRef({})
  const [draftPaths, setDraftPaths] = useState(() => new Set())
  const liveFileRef = useRef(null)
  // Files whose co-editing session holds typing it has not written
  // (lib/heldTyping.js): typing here on top of it is not saved until it is.
  const heldRef = useRef(null)
  heldRef.current ??= heldTyping()
  // This stay in the source: this browser's copies of typing not saved yet
  // (lib/typingCopies.js), and `leaving`, the files whose editor closed on
  // co-edited typing not yet confirmed, which its session sends for a moment
  // longer: path -> { draft, stop }.
  // Per file, too: `saves`, those this typing has not taken in yet. One that
  // got no answer may have landed, so the next save settles them before
  // anything newer is merged with this typing (lib/projectTextSave.js). The
  // text here is not saved until that is done. And `choices`, where
  // only a choice can go on (a save's `choice`): nothing saves that file, by
  // itself, on Done or on leaving it, until the choice is made.
  const typingScope = source.typingScope ?? source.id
  const stay = useMemo(() => ({
    copies: typingCopies(typingScope), leaving: new Map(), saves: {}, choices: {}, open: true,
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }), [source.id, typingScope])
  const { copies } = stay
  // That typing is shown or saved here again: it goes on from here alone.
  const endLeaving = useCallback(path => {
    for (const [left, { stop }] of [...stay.leaving]) {
      if (!isAtOrUnder(left, path)) continue
      stay.leaving.delete(left)
      stop()
    }
  }, [stay])
  // The file that was shown, for keeping its edit when another takes its place.
  const shownRef = useRef(null)
  // A shown file whose edit is already kept elsewhere (a saved copy).
  const settledRef = useRef(null)

  const setDrafts = useCallback(update => {
    draftsRef.current = update(draftsRef.current)
    setDraftPaths(new Set(Object.keys(draftsRef.current)))
  }, [])

  const dropDrafts = useCallback(matches => {
    if (!Object.keys(draftsRef.current).some(matches)) return
    setDrafts(current => Object.fromEntries(Object.entries(current).filter(([path]) => !matches(path))))
  }, [setDrafts])

  // On a page of its own, showing a file opens one history entry, so Back
  // returns to the tree (a narrow layout shows one or the other).
  const { open: openFileView, close: closeFileView } = useHistoryDismiss(useCallback(() => {
    setOwnSelected(null)
  }, []))

  const expandTo = useCallback(filePath => {
    const folders = ancestorFolders(filePath)
    if (folders.length) setExpanded(current => new Set([...current, ...folders]))
  }, [])

  const openFileAt = useCallback(filePath => {
    if (!filePath) return
    setFolder(parentPath(filePath))
    expandTo(filePath)
    if (inProject) {
      onOpenFile(filePath)
      return
    }
    setOwnSelected(filePath)
    openFileView()
  }, [expandTo, inProject, onOpenFile, openFileView])

  // Inside a project a closed tab's kept edit goes with it.
  const openFilesRef = useRef(openFiles)
  openFilesRef.current = openFiles
  const openFilesKey = openFiles ? openFiles.join('\n') : null
  useEffect(() => {
    if (openFilesKey == null) return
    const open = new Set(openFilesKey ? openFilesKey.split('\n') : [])
    for (const path of Object.keys(draftsRef.current)) {
      if (!open.has(path) && !stay.leaving.has(path)) copies.release(path)
    }
    dropDrafts(path => !open.has(path))
  }, [copies, dropDrafts, openFilesKey, stay])

  // A moved file or folder takes its open file and kept edits along.
  const followMove = useCallback((from, to) => {
    const live = liveFileRef.current
    setDrafts(current => ({
      ...Object.fromEntries(Object.entries(current).map(([path, draft]) => [movedPath(path, from, to), draft])),
      // The shown file's edit moves with it and comes back at its new path.
      ...(live?.dirty && isAtOrUnder(live.selected, from)
        ? { [movedPath(live.selected, from, to)]: { content: live.content, baseline: live.baseline, revision: live.revision } }
        : {}),
    }))
    if (live?.dirty && isAtOrUnder(live.selected, from)) settledRef.current = live.selected
    heldRef.current.moved(from, to)
    stay.saves = Object.fromEntries(Object.entries(stay.saves)
      .map(([path, saves]) => [movedPath(path, from, to), saves]))
    stay.choices = Object.fromEntries(Object.entries(stay.choices)
      .map(([path, card]) => [movedPath(path, from, to), card]))
    endLeaving(from)
    copies.moved(from, to)
    if (inProject) onFilesMoved?.(from, to)
    else setOwnSelected(current => (current ? movedPath(current, from, to) : current))
  }, [copies, endLeaving, inProject, onFilesMoved, setDrafts, stay])

  const followMoveRef = useRef(followMove)
  followMoveRef.current = followMove

  // What is known of the saves of a file's typing, or of all in a folder.
  const forgetSaves = useCallback(path => {
    for (const left of Object.keys(stay.choices)) if (isAtOrUnder(left, path)) liveOffRef.current.delete(left)
    for (const known of [stay.saves, stay.choices, typedFromRef.current]) {
      for (const left of Object.keys(known)) if (isAtOrUnder(left, path)) delete known[left]
    }
  }, [stay])

  // The person lets go of a file's typing, or of all in a folder.
  const discardTyping = useCallback(path => {
    dropDrafts(draft => isAtOrUnder(draft, path))
    endLeaving(path)
    forgetSaves(path)
    copies.drop(path)
    const shown = liveFileRef.current?.selected
    if (shown && isAtOrUnder(shown, path)) settledRef.current = shown
  }, [copies, dropDrafts, endLeaving, forgetSaves])
  useEffect(() => {
    if (!discardTypingRef) return undefined
    discardTypingRef.current = discardTyping
    return () => { discardTypingRef.current = null }
  }, [discardTyping, discardTypingRef])

  // A deleted file or folder closes what was open inside it.
  const forgetRemoved = useCallback(path => {
    discardTyping(path)
    heldRef.current.removed(path)
    if (inProject) onFilesRemoved?.(path)
    else setOwnSelected(current => (current && isAtOrUnder(current, path) ? null : current))
  }, [discardTyping, inProject, onFilesRemoved])

  // Leaving the file on a page of its own also leaves its history entry.
  useEffect(() => {
    if (!inProject && !selected) closeFileView()
  }, [closeFileView, inProject, selected])

  // Opening a folder makes it where new files go; closing it hands that back
  // to the folder around it.
  const toggleFolder = useCallback(path => {
    const closing = expanded.has(path)
    setFolder(current => folderAfterToggle(current, path, closing))
    setExpanded(current => {
      const next = new Set(current)
      if (closing) next.delete(path)
      else next.add(path)
      return next
    })
  }, [expanded])

  // A new project starts with closed folders and no kept edits.
  const firstSourceRef = useRef(source.id)
  useEffect(() => {
    if (firstSourceRef.current === source.id) return
    firstSourceRef.current = source.id
    setOwnSelected(null)
    setExpanded(new Set())
    setFolder('')
    setDrafts(() => ({}))
    heldRef.current = heldTyping()
  }, [setDrafts, source.id])

  // ── Root listing (open folders load their own): only reveal a spinner if
  // the scan stays silent past SLOW_SCAN_DELAY_MS.
  const filesQuery = useQuery({
    queryKey: source.filesKey(''),
    queryFn: async ({ signal }) => jsonOrThrow(
      await source.files('', { signal }),
      'Files failed:',
    ),
    placeholderData: keepPreviousData,
  })
  const gitQuery = useQuery({
    queryKey: source.gitStatusKey(),
    queryFn: async ({ signal }) => jsonOrThrow(
      await source.gitStatus({ signal }),
      'Changes failed:',
    ),
    staleTime: 5_000,
  })
  const gitStatus = gitQuery.data
  const gitChanges = useMemo(() => gitStatus?.changes || [], [gitStatus?.changes])
  const gitTotal = gitChangeCount(gitStatus)
  const onlyNewSharedFiles = onlyUntrackedSharedFiles(gitStatus)
  const [commitMessage, setCommitMessage] = useState('')
  const [discardBusy, setDiscardBusy] = useState(false)
  const [discardError, setDiscardError] = useState('')
  const [versionBusy, setVersionBusy] = useState(false)
  const [versionError, setVersionError] = useState('')
  // Type-to-filter narrows the tree to matching files and the folders that
  // hold them (from one recursive listing, not a read of every folder); Enter
  // opens the best match wherever it is.
  const [filter, setFilter] = useState('')
  const filterNeedle = filter.trim()
  const fileIndex = useProjectFileIndex(source, !!filterNeedle)
  const filterMatch = useMemo(() => {
    if (!filterNeedle || !fileIndex.data) return null
    if (fileIndex.data.truncated) return { folders: null, first: null }
    const lower = filterNeedle.toLowerCase()
    const matches = filterEntries(fileIndex.data.files, filterNeedle)
    const folders = new Set(matches.flatMap(entry => ancestorFolders(entry.path)))
    const depth = path => path.split('/').length
    const first = [...matches].sort((a, b) => (
      Number(!a.name.toLowerCase().startsWith(lower)) - Number(!b.name.toLowerCase().startsWith(lower))
      || depth(a.path) - depth(b.path)
      || a.path.localeCompare(b.path)
    ))[0] || null
    return { folders, first }
  }, [fileIndex.data, filterNeedle])
  // undefined while the index loads; null when it cannot tell (see ProjectFileTree).
  const filterFolders = !filterNeedle ? undefined : filterMatch ? filterMatch.folders : fileIndex.isError ? null : undefined
  const [slowScan, setSlowScan] = useState(false)
  useEffect(() => {
    if (!filesQuery.isFetching) { setSlowScan(false); return undefined }
    const timer = setTimeout(() => setSlowScan(true), SLOW_SCAN_DELAY_MS)
    return () => clearTimeout(timer)
  }, [filesQuery.isFetching])

  // ── Inspection surface state (driven by `selected`) ─────────────────────────
  const [fileKind, setFileKind] = useState('none') // none|text|image|pdf|binary|error
  const [content, setContent] = useState('')
  const [baseline, setBaseline] = useState('')
  const [revision, setRevision] = useState(null)
  const [remoteChange, setRemoteChange] = useState(null)
  const [htmlPreview, setHtmlPreview] = useState('')
  const [htmlPreviewError, setHtmlPreviewError] = useState('')
  const [objectUrl, setObjectUrl] = useState(null)
  const [pdfData, setPdfData] = useState(null)
  const [fileError, setFileError] = useState('')
  const [fileLoading, setFileLoading] = useState(false)
  const [editing, setEditing] = useState(false)
  const [viewSelection, setViewSelection] = useState(null)
  const [highlighted, setHighlighted] = useState(null)
  const [lightboxOpen, setLightboxOpen] = useState(false)
  // File actions (create, move, delete, upload) hold the tree; saving typing
  // has its own flag, so the tree stays usable while a file saves itself.
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  // "A file named … already exists here", from a new file or an upload; it
  // goes once another file opens or a new name is typed.
  const [existsError, setExistsError] = useState('')
  useEffect(() => { setExistsError('') }, [selected])
  // Until a newly shown file has loaded, the text here is the last one's.
  const loadedFileRef = useRef(null)
  const loaded = !!selected && loadedFileRef.current === selected
  // Text put back as it was is not saved either while a save of it has no answer.
  const dirty = fileKind === 'text' && loaded && (content !== baseline || !!stay.saves[selected]?.unsettled)
  liveFileRef.current = { selected, dirty, editing, revision, content, baseline }
  // The save of the shown file under way: { path, text }.
  const savingRef = useRef(null)
  const afterSaveTimer = useRef(null)
  // The text whose save just failed: autosave waits for more typing (or
  // Done) instead of retrying the same failure.
  const failedTextRef = useRef(null)
  const saveFileRef = useRef(null)
  // Why a file's text is not saved, shown beside it: { path, message, held }.
  // `held`: the co-editing session keeps typing the server will not write
  // yet, and this editor's own typing waits for it (heldRef); it stays
  // until that typing is in the file. Otherwise this editor's save was
  // refused; it stays until a save lands.
  const [notSaved, setNotSaved] = useState(null)
  const [savingHeld, setSavingHeld] = useState(false)
  // All are about the file shown, not the next one while it loads.
  useEffect(() => { setNotSaved(null); setRemoteChange(null); failedTextRef.current = null }, [selected])
  // The newest project change this page has heard of (the poll below).
  const changesCursorRef = useRef(null)
  const askChoice = useCallback((path, card) => {
    stay.choices[path] = card
    delete stay.saves[path]
    setNotSaved(current => (current?.held ? current : null))
    setRemoteChange(card)
  }, [stay])
  const choiceMade = useCallback(path => {
    forgetSaves(path)
    setRemoteChange(null)
  }, [forgetSaves])

  // Per file with unsaved typing that replaced someone else's lines when it
  // took their edit in: the revision (and text) that typing started from.
  // Every save sends it, so the server checks the combination against the
  // edit it replaced and records a clash, telling the person whose lines were
  // replaced, rather than silently overwriting them. Typing that combined
  // cleanly continues from the newer version instead. Cleared once saved.
  const typedFromRef = useRef({})
  const noteTypedFrom = useCallback((path, typedRevision, text) => {
    if (path && !typedFromRef.current[path]) typedFromRef.current[path] = { revision: typedRevision, text }
  }, [])

  // Write typed text into the file, combined with anything that reached it
  // meanwhile (lib/projectTextSave.js). Resolves to { saved, revision }.
  const persistText = useCallback((path, text, base, baseRevision) => {
    const save = async () => {
      heldRef.current.check(path)
      if (stay.choices[path]) throw Object.assign(new Error('This file waits for a choice.'), { choice: stay.choices[path] })
      endLeaving(path)
      const overtaken = beginSave(source, path)
      const saves = stay.saves[path] ??= openSaves()
      try {
        // Text a co-editing session handed back comes without its revision.
        const revision = baseRevision || await textRevision(base)
        const noted = typedFromRef.current[path]
        const typedFrom = noted ? { text: noted.text, revision: noted.revision || await textRevision(noted.text) } : { revision, text: base }
        const result = await saveTypedText(source, {
          path, text, base, baseRevision: revision, typedFrom, overtaken,
          since: changesCursorRef.current, saves,
        })
        if (noted && typedFromRef.current[path] === noted) delete typedFromRef.current[path]
        // The typing goes on from what the file holds now. A later save's does so itself.
        if (!overtaken()) delete stay.saves[path]
        return result
      } catch (cause) {
        // What to ask about the file's typing is a later save's to say.
        if (!overtaken() && cause?.choice) {
          delete stay.saves[path]
          stay.choices[path] = cause.choice
        }
        throw cause
      }
    }
    const work = save()
    copies.saving(path, text, work)
    return work
  }, [copies, endLeaving, source, stay])

  // A file left with typing not yet saved keeps it as a draft (shown again on
  // return) and saves it in the background like any other typing. The saved
  // change then shows in the changes list (and, for an app, as unpublished).
  const outputChangedRef = useRef(null)
  const saveDraftInBackground = useCallback((path, draft) => {
    copies.note(path, draft.content)
    copies.flush()
    void persistText(path, draft.content, draft.baseline, draft.revision).then(() => {
      if (draftsRef.current[path] === draft) dropDrafts(candidate => candidate === path)
      void queryClient.invalidateQueries({ queryKey: source.gitStatusKey() })
      void outputChangedRef.current(path, { typing: true })
    }).catch(cause => {
      // Kept as a draft; showing the file again saves it again, or asks. One
      // that can not be shown again (its tab closed, its name gone) has its copy offered.
      if (cause?.code === 'file_moved' && !openFilesRef.current) dropDrafts(candidate => candidate === path)
      if (!draftsRef.current[path] && liveFileRef.current?.selected !== path) copies.release(path)
    })
  }, [copies, dropDrafts, persistText, queryClient, source])

  // Co-editing (lib/liveDocument.js): while the open file's session is up,
  // everyone's typing meets in one text on the server, which keeps it; the
  // text is then never "unsaved" here, only briefly unconfirmed. Files that
  // cannot be co-edited (a project nobody else works on, a large file) keep
  // the ordinary save path.
  const liveUpRef = useRef(null)
  const liveOffRef = useRef(new Set())
  const [livePending, setLivePending] = useState(false)
  // Who else has the shown file open (each person once).
  const [peers, setPeers] = useState([])
  const editorChanged = useCallback(text => {
    setContent(text)
    // The page or the file can go before this renders.
    copies.note(shownRef.current.selected, text)
    if (liveUpRef.current && liveUpRef.current === liveFileRef.current?.selected) setBaseline(text)
    else shownRef.current = { ...shownRef.current, content: text, dirty: text !== shownRef.current.baseline || !!stay.saves[shownRef.current.selected]?.unsettled }
  }, [copies, stay])
  // Co-editing ended. Typing it could not get confirmed goes the ordinary
  // way, which combines it with the file line by line (typing the server did
  // accept is already in the file, so it combines as the same change). With
  // access ended too, that save's refusal is what tells the person, rather
  // than the typing quietly showing as saved.
  // Held (`held`): the session keeps the typing it took (the handoff's
  // base) and this editor's typing on top stays unsaved until that is in
  // the file. A clash on joining means the session held nothing (it says
  // so before its text).
  const liveEnded = useCallback((path, handoff) => {
    if (handoff.mounted && liveUpRef.current === path) liveUpRef.current = null
    if (handoff.reason === 'unavailable' || handoff.reason === 'ended') liveOffRef.current.add(path)
    if (handoff.reason === 'conflict') heldRef.current.release(path)
    if (handoff.reason === 'held') {
      heldRef.current.hold(path, handoff.message)
      setNotSaved({ path, message: handoff.message, held: true })
    }
    // The base is only what this editor's typing merges with; whether the
    // session still holds its typing is the session's to say (heldTyping.js).
    if (handoff.mounted) {
      setLivePending(false)
      if (liveFileRef.current?.selected !== path) return
      setContent(handoff.text); setBaseline(handoff.base); setRevision(null)
      return
    }
    // Its editor closed first (liveLeft). Typing that went on from here
    // meanwhile is no longer this session's.
    const leaving = stay.leaving.get(path)
    if (!leaving) return
    stay.leaving.delete(path)
    const { draft } = leaving
    if (stay.open && liveFileRef.current?.selected === path) {
      setContent(current => mergeText(draft.content, current, handoff.text).text)
      setBaseline(handoff.pending ? handoff.base : handoff.text); setRevision(null)
    } else if (handoff.pending) {
      const unsent = { content: handoff.text, baseline: handoff.base, revision: null }
      if (draftsRef.current[path] === draft) setDrafts(current => ({ ...current, [path]: unsent }))
      saveDraftInBackground(path, unsent)
    } else {
      if (draftsRef.current[path] === draft) dropDrafts(candidate => candidate === path)
      copies.drop(path, draft.content)
    }
    if (!stay.open && !stay.leaving.size) copies.close()
  }, [copies, dropDrafts, saveDraftInBackground, setDrafts, stay])
  // The co-editing editor of a file closed, on another file, another view of
  // this one, or with the project. Its session sends what is not confirmed
  // for a moment longer (liveEnded says how that went); until then that is
  // unsaved typing like any other.
  const liveLeft = useCallback((path, left) => {
    const joined = liveUpRef.current === path
    if (joined) liveUpRef.current = null
    setLivePending(false)
    setPeers([])
    // Typing from before the session answered is this editor's own, and
    // typing the person let go of is no one's.
    if (!joined || settledRef.current === path) { left.stop(); return }
    if (!left.pending) { copies.drop(path); return }
    const draft = { content: left.text, baseline: left.base, revision: null }
    stay.leaving.set(path, { draft, stop: left.stop })
    copies.note(path, left.text)
    copies.flush()
    if (stay.open && liveFileRef.current?.selected === path) {
      setBaseline(left.base); setRevision(null)
    } else if (stay.open) setDrafts(current => ({ ...current, [path]: draft }))
  }, [copies, setDrafts, stay])
  const liveDocument = !readOnly && source.documentUrl && selected && !liveOffRef.current.has(selected)
    ? {
        url: source.documentUrl,
        token: projectDocumentToken,
        renewToken: renewProjectDocumentToken,
        path: selected,
        opened: baseline,
        onUp: text => {
          liveUpRef.current = selected
          beginSave(source, selected)
          heldRef.current.release(selected)
          delete stay.saves[selected]
          if (liveFileRef.current?.selected !== selected) return
          delete stay.choices[selected]
          setContent(text); setBaseline(text); setRemoteChange(null); setNotSaved(null)
        },
        onPending: pending => { if (liveUpRef.current === selected) setLivePending(pending) },
        onPeers: list => {
          if (liveFileRef.current?.selected !== selected) return
          setPeers([...new Map(list.map(peer => [peer.actor, peer])).values()])
        },
        onDetach: left => liveLeft(selected, left),
        onEnd: handoff => liveEnded(selected, handoff),
      }
    : null
  const unconfirmed = livePending && liveUpRef.current === selected
  // A text file open to read loads the editor's code, so Edit normally shows
  // the editor at once; the project screen alone never downloads it.
  useEffect(() => {
    if (!readOnly && fileKind === 'text' && loaded) loadCodeEditor().catch(() => { /* Edit tries again */ })
  }, [fileKind, loaded, readOnly])
  const shownNotSaved = notSaved?.path === selected && fileKind === 'text' ? notSaved : null

  // The copy of the shown file's typing follows it; typed back to what is
  // saved, there is nothing to keep.
  useEffect(() => {
    if (!loaded) return
    if (dirty || unconfirmed) copies.note(selected, content)
    else copies.drop(selected)
  }, [content, copies, dirty, loaded, selected, unconfirmed])
  // Closing or reloading the page asks first while something is not saved.
  const holdsTyping = dirty || unconfirmed || draftPaths.size > 0
  useEffect(() => {
    if (!holdsTyping) return undefined
    const ask = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', ask)
    return () => window.removeEventListener('beforeunload', ask)
  }, [holdsTyping])

  const pendingEditRef = useRef(null)

  // An artifact request enters the editor in a kept tab; a draft in the shown
  // tab stays with its own tab.
  useEffect(() => {
    const requestedPath = typeof requestedFile === 'string' ? requestedFile : requestedFile?.path
    if (!requestedPath) return
    pendingEditRef.current = requestedPath
    setViewSelection({ sourceId: source.id, path: requestedPath, mode: 'code' })
    onRequestedFileHandled?.()
    if (selected === requestedPath && loadedFileRef.current === requestedPath) {
      if (!readOnly && fileKind === 'text' && content.length <= EDIT_CHARS) setEditing(true)
      pendingEditRef.current = null
      return
    }
    openFileAt(requestedPath)
  // This is a one-shot request, not a reaction to subsequent file changes.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestedFile, source.id])

  // A fresh project entry fills the empty side pane with the main file, read
  // only. It never replaces a selection or a draft, and the narrow layout keeps
  // its file list because it has no empty pane to fill.
  const finderRef = useRef(null)
  // Narrower than the wide layout (a phone, or a narrow pane): long lines
  // wrap in the editor and saved changes read inline.
  const [narrow, setNarrow] = useState(false)
  useEffect(() => {
    const node = finderRef.current
    if (!node || typeof ResizeObserver !== 'function') return undefined
    const observer = new ResizeObserver(() => setNarrow(node.clientWidth < dpx(FINDER_WIDE_MIN_PX)))
    observer.observe(node)
    return () => observer.disconnect()
  }, [])
  const [diffLayout, diffLayouts] = useDiffLayout(narrow)
  useEffect(() => {
    if (!entryFile?.path) return undefined
    const frame = requestAnimationFrame(() => {
      onEntryFileHandled?.()
      const wide = (finderRef.current?.clientWidth || 0) >= dpx(FINDER_WIDE_MIN_PX)
      if (!wide || liveFileRef.current?.selected || liveFileRef.current?.dirty) return
      setOwnSelected(entryFile.path)
      setFolder(parentPath(entryFile.path))
      expandTo(entryFile.path)
    })
    return () => cancelAnimationFrame(frame)
  // One request per entry key; later file changes must not re-trigger it.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entryFile?.key, source.id])

  const objectUrlRef = useRef(null)
  const replaceObjectUrl = useCallback((next) => {
    if (objectUrlRef.current) URL.revokeObjectURL(objectUrlRef.current)
    objectUrlRef.current = next
    setObjectUrl(next)
  }, [])
  useEffect(() => () => { if (objectUrlRef.current) URL.revokeObjectURL(objectUrlRef.current) }, [])

  // Window big files to the head, cut on a line boundary so the preview can
  // show real line numbers and an honest "showing N of M lines".
  const codeWindow = useMemo(
    () => (fileKind === 'text' ? windowedCode(content, WINDOW_CHARS) : null),
    [fileKind, content],
  )
  const windowed = !!codeWindow?.windowed
  const tooLargeToEdit = !readOnly && fileKind === 'text' && content.length > EDIT_CHARS
  const codeLike = selected && CODE_EXTS.has(extensionOf(selected))
  const htmlLike = selected && ['html', 'htm'].includes(extensionOf(selected))
  const markdownLike = selected && ['md', 'markdown'].includes(extensionOf(selected))
  const csvLike = selected && extensionOf(selected) === 'csv'
  const selectedGitChange = useMemo(
    () => gitChanges.find(change => change.path === selected) || null,
    [gitChanges, selected],
  )
  const checkSelectedGitChange = !!selected && (!!selectedGitChange || !!gitStatus?.truncated)
  const gitDiffQuery = useQuery({
    queryKey: source.gitDiffKey(selected || ''),
    queryFn: async ({ signal }) => jsonOrThrow(
      await source.gitDiff(selected, { signal }),
      'File changes failed:',
    ),
    enabled: checkSelectedGitChange,
    staleTime: 5_000,
  })
  const previewable = (fileKind === 'text' && (markdownLike || htmlLike || csvLike)) || ['image', 'pdf', 'binary'].includes(fileKind)
  const fileView = viewSelection?.sourceId === source.id && viewSelection.path === selected ? viewSelection.mode : selectedGitChange?.status === 'deleted' ? 'changes' : previewable ? 'preview' : 'code'
  // The view switch shows only when there is something to switch between.
  const viewCount = Number(previewable) + Number(fileKind === 'text') + Number(!!gitStatus?.available)
  // The table and the live preview are for smaller files. A view being edited in
  // keeps what it opened with, though: swapped mid-word, it would close under
  // the person typing. Until a newly shown file has loaded, the text here is
  // the last one's, so it says nothing about this one. A table has an input for
  // each cell, so it is kept only for what was typed in it: long text that
  // comes from anywhere else opens as text, and stays that way.
  const editorView = editing && loaded ? `${selected} ${fileView}` : ''
  const [openedView, setOpenedView] = useState({ view: '', windowed: false, typed: null })
  const outgrown = csvLike && windowed && !openedView.windowed && openedView.typed !== content
  const kept = openedView.view === editorView && !outgrown
  if (!kept) setOpenedView({ view: editorView, windowed, typed: null })
  const plainView = editorView && kept ? openedView.windowed : windowed
  const csvRows = useMemo(
    () => (fileKind === 'text' && csvLike && !plainView ? parseProjectCsv(content) : []),
    [content, csvLike, fileKind, plainView],
  )
  function selectView(mode) { setViewSelection({ sourceId: source.id, path: selected, mode }) }
  function openChange(filePath) {
    setViewSelection({ sourceId: source.id, path: filePath, mode: 'changes' })
    openFileAt(filePath)
  }
  const selectedChangeRef = useRef(null)
  selectedChangeRef.current = selectedGitChange
  const gitDiff = gitDiffQuery.data
  const changedLines = useMemo(
    () => new Set(gitDiff?.changed_lines || []),
    [gitDiff?.changed_lines],
  )

  // Load whatever `selected` names. Supersede an in-flight read (AbortController)
  // and keep the previously-shown file until the new one arrives.
  useEffect(() => {
    // The file that was shown keeps its unsaved edit while another takes its
    // place (another tab, the tree, Back); showing it again restores it. A
    // closed tab's edit goes with the tab.
    const previous = shownRef.current
    const settled = settledRef.current
    settledRef.current = null
    // The same file through a changed source (the person's role): typing in
    // it stays.
    const again = previous?.selected === selected && previous.sourceId === source.id
    if (again && previous.dirty) return undefined
    if (previous?.selected && previous.selected !== selected && previous.dirty) {
      if (previous.selected !== settled && (!openFilesRef.current || openFilesRef.current.includes(previous.selected))) {
        const draft = { content: previous.content, baseline: previous.baseline, revision: previous.revision }
        setDrafts(current => ({ ...current, [previous.selected]: draft }))
        saveDraftInBackground(previous.selected, draft)
      } else copies.release(previous.selected)
    }
    if (!selected) {
      setFileKind('none'); setContent(''); setBaseline(''); setHighlighted(null)
      setRevision(null); setRemoteChange(null)
      setPdfData(null); replaceObjectUrl(null); setFileError(''); setEditing(false)
      // Nothing is shown now, so a later Edit source on the same file loads it
      // again, into the editor.
      loadedFileRef.current = null
      return undefined
    }
    const draft = draftsRef.current[selected] || stay.leaving.get(selected)?.draft
    if (draft) {
      endLeaving(selected)
      dropDrafts(path => path === selected)
      setContent(draft.content); setBaseline(draft.baseline); setRevision(draft.revision)
      setFileKind('text'); setEditing(true); setFileError('')
      setPdfData(null); replaceObjectUrl(null)
      const choice = stay.choices[selected]
      setRemoteChange(choice || null)
      // Co-editing would send the typing the choice is about (choiceMade
      // allows it again).
      if (choice) liveOffRef.current.add(selected)
      loadedFileRef.current = selected
      // A restored draft is already being edited: no later plain load may
      // inherit its pending edit.
      pendingEditRef.current = null
      return undefined
    }
    // Opened as the file is now: nothing typed here is waiting to be saved.
    delete stay.saves[selected]
    delete stay.choices[selected]
    const controller = new AbortController()
    let active = true
    if (!again) loadedFileRef.current = null
    setFileError('')
    setEditing(false)
    const spinner = setTimeout(() => { if (active) setFileLoading(true) }, SLOW_SCAN_DELAY_MS)
    ;(async () => {
      try {
        const res = await source.readFile(selected, { signal: controller.signal })
        if (!active) return
        if (res.status === 404 && selectedChangeRef.current?.status === 'deleted') {
          setFileKind('deleted'); setContent(''); setBaseline(''); setRevision(null); setRemoteChange(null)
          setPdfData(null); replaceObjectUrl(null)
          return
        }
        const type = res.headers.get('content-type') || ''
        if (type.includes('application/json')) {
          const data = await jsonOrThrow(res, 'File open failed:')
          if (!active || (again && liveFileRef.current.dirty)) return
          setContent(data.content); setBaseline(data.content); setFileKind('text')
          loadedFileRef.current = selected
          if (pendingEditRef.current === selected) {
            if (!readOnly && data.content.length <= EDIT_CHARS) setEditing(true)
            pendingEditRef.current = null
          }
          setRevision(data.revision || null); setRemoteChange(null)
          setPdfData(null); replaceObjectUrl(null)
        } else if (res.ok) {
          const blob = await res.blob()
          if (!active) return
          const isPdf = blob.type === 'application/pdf' || selected.toLowerCase().endsWith('.pdf')
          if (isPdf) {
            replaceObjectUrl(null)
            setPdfData(new Uint8Array(await blob.arrayBuffer())); setFileKind('pdf')
          } else if (blob.type.startsWith('image/')) {
            setPdfData(null); replaceObjectUrl(URL.createObjectURL(blob)); setFileKind('image')
          } else {
            setPdfData(null); replaceObjectUrl(URL.createObjectURL(blob)); setFileKind('binary')
          }
          setContent(''); setBaseline('')
          setRevision(res.headers.get('etag')?.replaceAll('"', '') || null)
          setRemoteChange(null)
        } else {
          throw new Error(`File open failed: ${res.status}`)
        }
      } catch (cause) {
        if (!active || cause?.name === 'AbortError') return
        setFileError(cause?.message || 'Could not open that file.')
        setFileKind('error')
      } finally {
        if (active) {
          if (pendingEditRef.current === selected) pendingEditRef.current = null
          setFileLoading(false)
        }
      }
    })()
    return () => { active = false; controller.abort(); clearTimeout(spinner) }
  }, [source, selected, replaceObjectUrl, readOnly, copies, dropDrafts, endLeaving, setDrafts, saveDraftInBackground, stay])
  // Recorded after the effect above runs, so a switch still sees the file
  // being left.
  useEffect(() => { shownRef.current = { sourceId: source.id, selected, dirty, content, baseline, revision, readOnly, save: saveDraftInBackground } })
  // Leaving the project saves at once what was still waiting for a pause.
  useEffect(() => {
    stay.open = true
    return () => {
      stay.open = false
      const { selected: path, dirty: typed, readOnly: locked, save, content: text, baseline: base, revision: from } = shownRef.current
      const underWay = savingRef.current?.path === path && savingRef.current.text === text
      if (typed && !locked && !underWay && settledRef.current !== path) save(path, { content: text, baseline: base, revision: from })
      // The file's own editor closes after this (liveLeft).
      queueMicrotask(() => { if (!stay.open && !stay.leaving.size) stay.copies.close() })
    }
  }, [stay])

  // `replacing`: the text the person chose to give up for the file as it is
  // now. Typing added while it was read was not part of that choice, so the
  // choice then stays open.
  const refreshAgainRef = useRef(null)
  const refreshSelectedFromRemote = useCallback(async ({ replacing = null, change = null } = {}) => {
    const force = replacing !== null
    const typedSince = () => force && liveFileRef.current.content !== replacing
    const snapshot = liveFileRef.current
    if (!snapshot?.selected) return
    const selectedAtStart = snapshot.selected
    const heldAtStart = heldRef.current.readStarts(selectedAtStart)
    const res = await source.readFile(selectedAtStart)
    const type = res.headers.get('content-type') || ''
    // A missing or non-text file says nothing of the session. Its read is out
    // of date all the same when the hold it started under ended meanwhile:
    // answers can arrive out of order. Read again, also for a Load latest.
    if ((res.status === 404 || !type.includes('application/json'))
        && liveFileRef.current?.selected === selectedAtStart
        && heldRef.current.endedSince(selectedAtStart, heldAtStart)) {
      await refreshAgainRef.current({ replacing, change })
      return
    }
    if (res.status === 404) {
      if (liveFileRef.current?.selected !== selectedAtStart) return
      const movedTo = change?.prior_path === selectedAtStart ? change?.path || null : null
      if (movedTo) {
        // Renamed: the file, and any typing not saved yet, go on at its new name.
        setRemoteChange(null)
        followMoveRef.current(selectedAtStart, movedTo)
        return
      }
      askChoice(selectedAtStart, { deleted: true })
      return
    }
    if (type.includes('application/json')) {
      const data = await jsonOrThrow(res, 'File refresh failed:')
      if (liveFileRef.current?.selected !== selectedAtStart) return
      // Co-edited: changes from elsewhere reach the editor through its session.
      if (liveUpRef.current === selectedAtStart) return
      const nextRevision = data.revision || null
      // The session says whether it still holds typing it has not written,
      // whatever this file's view: once it does not, typing on top saves as
      // usual, merged with this version below like any change from elsewhere.
      const hold = 'held' in data ? heldRef.current.settle(selectedAtStart, data.held, heldAtStart) : null
      // The hold ended while this read was under way, so its file may be the
      // one from before: read it again, also for a person's Load latest.
      if (hold === 'outdated') { await refreshAgainRef.current({ replacing, change }); return }
      if (hold === 'released') {
        failedTextRef.current = null
        setNotSaved(current => (current?.path === selectedAtStart && current.held ? null : current))
      }
      // Still held: the file lacks the session's typing this editor's text
      // sits on, so taking the file in now would read as that typing removed.
      // The read that finds the hold ended takes it in.
      if (hold === 'held' && !force) return
      // Still waiting for a choice: between the typing and the file as it is now.
      const choice = stay.choices[selectedAtStart]
      if (choice && (!force || typedSince())) {
        askChoice(selectedAtStart, { content: data.content, revision: nextRevision, unsure: choice.unsure, replaced: choice.replaced })
        return
      }
      if (!force && nextRevision === liveFileRef.current?.revision) return
      // A save in flight settles this itself (persistText combines on conflict).
      if (!force && savingRef.current) return
      // What this read found may be this editor's own save, with or without
      // someone's edit on top: settle that save before merging anything.
      if (!force && stay.saves[selectedAtStart]?.unsettled) {
        void saveFileRef.current?.()
        return
      }
      const live = liveFileRef.current
      if (!force && live?.dirty) {
        // Someone else's edit arrives while this editor has typing not saved
        // yet: take it in around the typing; autosave writes the combination.
        // Where only a choice can keep both, the changed-elsewhere card asks.
        const combined = takeInNewerText(source, { text: live.content, base: live.baseline }, data.content)
        if (!combined) {
          askChoice(selectedAtStart, { content: data.content, revision: nextRevision })
          return
        }
        if (combined.clashed) noteTypedFrom(selectedAtStart, live.revision, live.baseline)
        setContent(combined.text)
        setBaseline(data.content)
        setRevision(nextRevision)
        setRemoteChange(null)
        return
      }
      choiceMade(selectedAtStart)
      setContent(data.content)
      setBaseline(data.content)
      setFileKind('text')
      loadedFileRef.current = selectedAtStart
      setRevision(nextRevision)
      setPdfData(null)
      replaceObjectUrl(null)
      if (force) setEditing(false)
      return
    }
    if (!res.ok) throw new Error(`File refresh failed: ${res.status}`)
    const nextRevision = res.headers.get('etag')?.replaceAll('"', '') || null
    if (!force && nextRevision && nextRevision === liveFileRef.current?.revision) return
    const blob = await res.blob()
    const isPdf = blob.type === 'application/pdf' || selectedAtStart.toLowerCase().endsWith('.pdf')
    const pdf = isPdf ? new Uint8Array(await blob.arrayBuffer()) : null
    if (liveFileRef.current?.selected !== selectedAtStart) return
    const waiting = liveFileRef.current.dirty || copies.text(selectedAtStart) !== undefined || stay.choices[selectedAtStart]
    if (typedSince() || (!force && waiting)) {
      // No longer text, with typing not saved yet: a save in flight finds
      // that out itself; otherwise ask now.
      if (!savingRef.current) askChoice(selectedAtStart, { notText: true })
      return
    }
    loadedFileRef.current = null
    if (isPdf) {
      replaceObjectUrl(null)
      setPdfData(pdf)
      setFileKind('pdf')
    } else if (blob.type.startsWith('image/')) {
      setPdfData(null)
      replaceObjectUrl(URL.createObjectURL(blob))
      setFileKind('image')
    } else {
      setPdfData(null)
      replaceObjectUrl(URL.createObjectURL(blob))
      setFileKind('binary')
    }
    choiceMade(selectedAtStart)
    setContent('')
    setBaseline('')
    setRevision(nextRevision)
    if (force) setEditing(false)
  }, [askChoice, choiceMade, copies, noteTypedFrom, replaceObjectUrl, source, stay])
  useEffect(() => { refreshAgainRef.current = refreshSelectedFromRemote }, [refreshSelectedFromRemote])

  // The durable cursor repairs missed owner events and gives invited editors
  // the same near-live file refresh without granting them the shell event
  // stream. Clean files update automatically; dirty drafts are never replaced.
  useEffect(() => {
    if (!source.liveSync || !source.changes) return undefined
    let active = true
    let cursor = null
    changesCursorRef.current = null
    let controller = null
    let timer = null
    let delay = PROJECT_CHANGES_ACTIVE_MS
    const handleChanges = async (changes, truncated = false) => {
      if (!active) return false
      const changed = truncated || (changes?.length ?? 0) > 0
      const selectedNow = liveFileRef.current?.selected
      // A held file is read again at every check, changed or not: its
      // session's typing can land with no change left to hear of (already in
      // the file when an earlier change was read), and only a read says the
      // hold ended (lib/heldTyping.js).
      const held = !!(selectedNow && heldRef.current.of(selectedNow))
      if (!changed && !held) return false
      if (changed) await refreshSourceViews(queryClient, source, projectQueries.keys.artifacts(projectId))
      if (
        selectedNow
        && (held || truncated || (changes || []).some(change => (
          !change?.path
          || change.path === selectedNow
          || change.prior_path === selectedNow
        )))
      ) {
        const selectedChange = (changes || []).find(change => (
          !change?.path
          || change.path === selectedNow
          || change.prior_path === selectedNow
        )) || null
        try {
          await refreshSelectedFromRemote({ change: selectedChange })
        } catch { /* the completion-scheduled poll retries */ }
      }
      return changed
    }
    const schedule = (wait = delay) => {
      if (!active) return
      window.clearTimeout(timer)
      timer = window.setTimeout(() => { void poll() }, wait)
    }
    const poll = async () => {
      if (!active) return
      if (document.hidden) return
      controller = new AbortController()
      try {
        const establishingBaseline = cursor === null
        const payload = await jsonOrThrow(
          await source.changes(cursor, { signal: controller.signal }),
          'Project refresh failed:',
        )
        if (!active) return
        cursor = Number(payload.cursor || cursor || 0)
        changesCursorRef.current = cursor
        // Reconcile once after the baseline arrives. This closes the gap where
        // a save lands between the first file read and the first cursor read.
        const changed = await handleChanges(
          payload.changes || [],
          !!payload.truncated || establishingBaseline,
        )
        delay = nextProjectChangesDelay(delay, changed ? 'changed' : 'unchanged')
      } catch (cause) {
        if (cause?.name !== 'AbortError') delay = nextProjectChangesDelay(delay, 'failed')
      } finally {
        controller = null
        if (!document.hidden) schedule()
      }
    }
    const onLiveChange = event => {
      const detail = event?.detail
      if (String(detail?.projectId ?? '') !== String(projectId)) return
      void handleChanges(detail?.change ? [detail.change] : [], false)
    }
    const onVisibility = () => {
      if (document.hidden) {
        window.clearTimeout(timer)
        controller?.abort()
      } else {
        schedule(0)
      }
    }
    window.addEventListener('mobius:project-change', onLiveChange)
    document.addEventListener('visibilitychange', onVisibility)
    void poll()
    return () => {
      active = false
      controller?.abort()
      window.clearTimeout(timer)
      window.removeEventListener('mobius:project-change', onLiveChange)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [projectId, queryClient, refreshSelectedFromRemote, source])

  // Claims are expiring coordination hints. Selection/editing changes publish
  // immediately; a quiet heartbeat keeps the current scope visible.
  useEffect(() => {
    if (!source.claimWork) return undefined
    let active = true
    const claim = async () => {
      const target = selected || folder || null
      const summary = selected
        ? `${editing ? 'Editing' : 'Viewing'} ${selected}`
        : folder ? `Browsing ${folder}` : 'Browsing project files'
      try {
        await source.claimWork({ path: target, summary })
      } catch { /* coordination must never block the editor */ }
    }
    void claim()
    const timer = window.setInterval(() => { if (active) void claim() }, 30_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [editing, folder, selected, source])
  useEffect(() => () => {
    const release = source.releaseWork?.()
    release?.catch?.(() => {})
  }, [source])

  // HTML is a first-class live editing surface. Keep source text as the one
  // editable value and assemble its isolated preview separately, so typing can
  // repaint the result without replacing the source with an inlined build.
  useEffect(() => {
    setHtmlPreviewError('')
    if (fileKind !== 'text' || !htmlLike) {
      setHtmlPreview('')
      return undefined
    }
    let active = true
    const timer = window.setTimeout(() => {
      ;(async () => {
        try {
          const assembled = await assembleProjectHtmlPreview(
            content,
            selected,
            async dep => (await jsonOrThrow(
              await source.readFile(dep), 'Preview dependency failed:',
            )).content,
          )
          if (active) setHtmlPreview(assembled)
        } catch (cause) {
          if (active) setHtmlPreviewError(cause?.message || 'Could not refresh the preview.')
        }
      })()
    }, editing ? 120 : 0)
    return () => { active = false; window.clearTimeout(timer) }
  }, [content, editing, fileKind, htmlLike, selected, source])

  // Lazy syntax highlight for the read view of a code file (windowed head only).
  useEffect(() => {
    setHighlighted(null)
    if (fileKind !== 'text' || editing || !codeLike || !content) return
    let active = true
    const slice = windowedCode(content, WINDOW_CHARS).text
    const lang = HLJS_LANG[extensionOf(selected)]
    // highlight.js already escapes the code text; DOMPurify is defense-in-depth
    // before dangerouslySetInnerHTML (same posture as the markdown CodeBlock).
    highlightCode(slice, lang).then(html => { if (active && html) setHighlighted(DOMPurify.sanitize(html)) })
    return () => { active = false }
  }, [fileKind, editing, codeLike, content, selected])

  // ── File mutations ──────────────────────────────────────────────────────────
  const refetchWorkspace = useCallback(async () => {
    await refreshSourceViews(queryClient, source, projectQueries.keys.artifacts(projectId))
  }, [source, queryClient, projectId])

  // `typing`: the change is typing that saved itself mid-edit, not a
  // finished action (an upload, a move, a new file).
  async function refreshOutputAfterSourceChange(changedPath, { typing = false } = {}) {
    if (!onSourceChanged) return
    try {
      await onSourceChanged(changedPath, { typing })
    } catch (cause) {
      setError(cause?.message || 'The source changed, but its output could not update.')
    }
  }
  outputChangedRef.current = refreshOutputAfterSourceChange

  async function commitChanges(event) {
    event.preventDefault()
    const message = commitMessage.trim()
    if (!source.commitGit || !message || versionBusy) return
    setVersionBusy(true); setVersionError('')
    try {
      await jsonOrThrow(await source.commitGit({
        message,
        expected_head: gitStatus?.head || null,
      }), 'Commit failed:')
      setCommitMessage('')
      await refetchWorkspace()
    } catch (cause) {
      setVersionError(cause?.message || 'Could not commit these changes.')
    } finally { setVersionBusy(false) }
  }

  // Discard takes the listed changed files back to the last commit: one row,
  // or every row shown. Only the files the owner saw are sent, so a change
  // made since the list was read is never discarded unseen. Only a project's
  // own repository can discard; a shared one always refuses.
  const canDiscard = !readOnly && gitStatus?.repository_scope === 'project' && !!source.discardGit
  const discardChanges = canDiscard ? async paths => {
    const one = paths.length === 1
    if (!(await confirmDialog({ title: `Discard ${one ? `changes to ${paths[0]}` : `all ${paths.length} changes`}?`, message: `${one ? 'It goes' : 'Every changed file goes'} back to the last commit.`, confirmLabel: 'Discard', tone: 'danger' }))) return
    setDiscardBusy(true); setDiscardError('')
    try {
      const result = await jsonOrThrow(await source.discardGit(paths), 'Discard failed:')
      // The files are back, but Git still lists them as staged.
      if (result?.staging_error) setDiscardError(result.staging_error)
      await refetchWorkspace()
    } catch (cause) {
      setDiscardError(cause?.message || 'Could not discard these changes.')
      // A failure can still have changed files; show the list as it is now.
      await refetchWorkspace().catch(() => {})
    } finally { setDiscardBusy(false) }
  } : null

  // Writes this editor's typing into the file. Typing that continued while it
  // saved, and edits that arrived from others, are folded together.
  async function saveFile({ finish = false } = {}) {
    if (fileKind !== 'text' || savingRef.current) return
    const path = selected
    if (!dirty) {
      setNotSaved(current => (current?.held ? current : null))
      if (finish) setEditing(false)
      return
    }
    const text = content
    savingRef.current = { path, text }
    failedTextRef.current = null
    setSaving(true); setError('')
    try {
      const result = await persistText(path, text, baseline, revision)
      if (liveFileRef.current?.selected !== path || liveUpRef.current === path) return
      if (result.saved !== text) {
        setContent(mergeText(text, liveFileRef.current.content, result.saved).text)
      }
      setBaseline(result.saved)
      setRevision(result.revision)
      setRemoteChange(null)
      setNotSaved(null)
      if (finish && liveFileRef.current.content === text) setEditing(false)
      window.clearTimeout(afterSaveTimer.current?.id)
      const id = window.setTimeout(() => {
        afterSaveTimer.current = null
        void refetchWorkspace()
        void refreshOutputAfterSourceChange(path, { typing: true })
        // A change that landed while this save was in flight shows up now.
        void refreshSelectedFromRemote().catch(() => {})
      }, AFTER_SAVE_MS)
      afterSaveTimer.current = { id, path }
    } catch (cause) {
      if (cause?.code === 'file_moved') followMove(path, cause.movedTo)
      else if (cause?.code === 'overtaken') { /* the later save says how it went */ }
      else if (cause?.choice) {
        if (liveFileRef.current?.selected === path) askChoice(path, cause.choice)
      } else {
        failedTextRef.current = text
        setNotSaved({ path, ...saveFailure(cause), held: cause?.code === 'held' })
      }
    } finally {
      savingRef.current = null
      setSaving(false)
    }
  }

  // No Save button: typing saves itself shortly after each pause, and at once
  // when the page is hidden (a phone may discard it).
  const autosaves = () => dirty && !readOnly && !busy && !saving && !remoteChange && content !== failedTextRef.current
  const pageHiddenRef = useRef(null)
  pageHiddenRef.current = () => {
    copies.flush()
    if (autosaves()) void saveFile()
  }
  useEffect(() => {
    const onHide = event => { if (event.type === 'pagehide' || document.hidden) pageHiddenRef.current() }
    window.addEventListener('pagehide', onHide)
    document.addEventListener('visibilitychange', onHide)
    return () => {
      window.removeEventListener('pagehide', onHide)
      document.removeEventListener('visibilitychange', onHide)
    }
  }, [])
  useEffect(() => {
    if (!autosaves()) return undefined
    const timer = window.setTimeout(() => { void saveFile() }, AUTOSAVE_MS)
    return () => window.clearTimeout(timer)
    // saveFile reads the current render's state; the timer restarts with it,
    // and once held typing lands (notSaved clears).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dirty, busy, saving, remoteChange, content, notSaved])
  // A save that couldn't reach Möbius tries again by itself once the
  // connection is back. "Not saved" stays up while it tries, so the status
  // doesn't flicker; a save that lands clears it.
  saveFileRef.current = saveFile
  useEffect(() => {
    if (!notSaved?.offline || busy || saving || remoteChange) return undefined
    const retry = () => { void saveFileRef.current?.() }
    window.addEventListener('online', retry)
    // Möbius itself may have been the one away: try again every little while.
    const timer = window.setInterval(() => { if (navigator.onLine !== false) retry() }, OFFLINE_RETRY_MS)
    return () => { window.removeEventListener('online', retry); window.clearInterval(timer) }
  }, [notSaved, busy, saving, remoteChange])
  // Leaving the project does not wait for that longer pause.
  useEffect(() => () => {
    if (!afterSaveTimer.current) return
    window.clearTimeout(afterSaveTimer.current.id)
    void outputChangedRef.current(afterSaveTimer.current.path, { typing: true })
  }, [])

  const writeDraftCopy = (path, text) => saveDraftCopy(path, async target => {
    await jsonOrThrow(await source.writeFile(target, text, null), 'Draft copy failed:')
  })

  // Typing an earlier visit left (KeptTyping), as a file of its own.
  async function keepTyping(copy) {
    setBusy(true)
    try {
      const target = await writeDraftCopy(copy.path, copy.text)
      forgetLeftTyping(copy)
      await refetchWorkspace()
      await refreshOutputAfterSourceChange(target)
      openFileAt(target)
    } finally { setBusy(false) }
  }

  // The owner writes what the co-editing session holds, as her own change.
  // The read after it finds the hold ended and saves her typing on top.
  async function saveHeld() {
    const path = selected
    setSavingHeld(true); setFileError('')
    try {
      const { held } = await source.saveHeld(path)
      if (liveFileRef.current?.selected !== path) return
      if (held) setFileError(held.message || 'That could not be saved yet. Try again.')
      else await refreshSelectedFromRemote()
    } catch (cause) {
      if (liveFileRef.current?.selected === path) setFileError(cause?.message || 'That could not be saved.')
    } finally {
      setSavingHeld(false)
    }
  }

  async function saveConflictCopy() {
    if (!selected || busy || saving) return
    setBusy(true); setError('')
    try {
      const original = selected
      const target = await writeDraftCopy(original, content)
      copies.drop(original, content)
      // Left meanwhile, the project has saved or kept what was typed since.
      if (stay.open) {
        // The original goes back to the shared version, or closes when that
        // file is gone. What was typed while the copy was written goes on in
        // the new file; nothing is waited for before that, so no typing falls
        // between.
        const typed = copies.text(original)
          ?? (shownRef.current.selected === original ? shownRef.current : draftsRef.current[original])?.content ?? content
        if (typed !== content) {
          setDrafts(current => ({ ...current, [target]: { content: typed, baseline: content, revision: null } }))
          copies.moved(original, target)
        }
        discardTyping(original)
        setRemoteChange(null)
        openFileAt(target)
        if (remoteChange?.deleted) forgetRemoved(original)
      }
      await refetchWorkspace()
      await refreshOutputAfterSourceChange(target)
    } catch (cause) {
      setError(cause?.message || 'Could not preserve the draft as a copy.')
    } finally { setBusy(false) }
  }

  // The choice's other side: the file as it is now, whatever it holds.
  async function loadLatest() {
    if (busy || saving) return
    setBusy(true); setError('')
    try {
      await refreshSelectedFromRemote({ replacing: content })
    } catch (cause) {
      setError(saveFailure(cause).offline ? 'Couldn’t load the latest version. Your text is still here.' : cause?.message || 'Could not load the latest version.')
    } finally { setBusy(false) }
  }

  // Only for a save nothing can settle: the person has seen that the file
  // holds other text, and saves theirs over exactly that version.
  function saveMine() {
    setBaseline(remoteChange.content)
    setRevision(remoteChange.revision)
    choiceMade(selected)
  }

  function setCsvRows(rows) {
    const typed = serializeProjectCsv(rows, { bom: content.startsWith('\uFEFF') })
    setOpenedView(current => ({ ...current, typed }))
    setContent(typed)
  }

  function updateCsv(rowIndex, columnIndex, value) {
    setCsvRows(updateProjectCsvCell(csvRows, rowIndex, columnIndex, value))
  }

  function appendCsvRow() {
    setCsvRows(addProjectCsvRow(csvRows))
  }

  function appendCsvColumn() {
    setCsvRows(addProjectCsvColumn(csvRows))
  }

  async function downloadFile(target = selected) {
    if (!target) return
    try {
      const res = await source.readFile(target, { download: true })
      if (!res.ok) throw new Error(`Download failed: ${res.status}`)
      saveBlobAs(await res.blob(), target.split('/').pop())
    } catch (cause) {
      setError(cause?.message || 'Could not download that file.')
    }
  }

  // How many files a folder holds, when one bounded listing can say; null
  // when it cannot (too many to list, or the listing failed).
  async function filesInFolder(folderPath) {
    try {
      const data = await jsonOrThrow(await source.files(folderPath, { recursive: true }), 'Files failed:')
      return data?.truncated ? null : (data?.entries || []).filter(entry => entry.type !== 'directory').length
    } catch { return null }
  }

  async function deleteEntry(entryPath, entry = null) {
    if (busy) return
    const parent = parentPath(entryPath)
    let message = parent ? `From ${parent}.` : undefined
    if (entry?.type === 'directory') {
      const count = await filesInFolder(entryPath)
      const where = parent ? ` from ${parent}` : ''
      message = count === 0
        ? `This deletes the folder${where}. It holds no files.`
        : `This deletes the folder${where} and everything in it${count ? `: ${count} ${count === 1 ? 'file' : 'files'}` : ''}.`
    }
    if (!(await confirmDialog({ title: `Delete “${entryPath.split('/').pop()}”?`, message, confirmLabel: 'Delete', tone: 'danger' }))) return
    setBusy(true); setError('')
    try {
      await jsonOrThrow(await source.deleteFile(entryPath), 'File deletion failed:')
      forgetRemoved(entryPath)
      await refetchWorkspace()
      await refreshOutputAfterSourceChange(entryPath)
    } catch (cause) {
      setError(cause?.message || 'Could not delete that.')
    } finally { setBusy(false) }
  }

  // Rename + move both go through POST /{id}/move — rename keeps the parent dir,
  // move retargets it. `to` is the full destination path. With
  // createFolders false a destination folder that is not there is refused, not
  // made, and answered { folderMissing, source } so the caller can ask first;
  // passing that `source` back as expectSource moves only the item asked
  // about, and refuses (nothing moved) if another is at `from` by then.
  async function moveEntry(from, to, { createFolders = true, expectSource } = {}) {
    const target = String(to || '').trim()
    if (!target || target === from) return true
    setBusy(true); setError('')
    try {
      await jsonOrThrow(await source.move({
        from_path: from, to_path: target, create_parents: createFolders, expect_source: expectSource,
      }), 'Move failed:')
      followMove(from, target)
      await refetchWorkspace()
      await refreshOutputAfterSourceChange(target)
      return true
    } catch (cause) {
      if (cause?.code === 'parent_folder_missing') return { folderMissing: true, source: cause.detail?.source ?? undefined }
      setError(cause?.message || 'Could not move that.')
      return false
    } finally { setBusy(false) }
  }

  // ── Create / upload ───────────────────────────────────────────────────────
  const [creation, setCreation] = useState(null) // 'file' | 'folder' | null
  const [creationName, setCreationName] = useState('')
  const uploadRef = useRef(null)
  async function submitCreate(event) {
    event.preventDefault()
    const name = creationName.trim()
    if (!name || !creation || busy) return
    const target = joinPath(folder, name)
    setBusy(true); setError(''); setExistsError('')
    try {
      if (creation === 'file') {
        await jsonOrThrow(await source.writeFile(target, '', null), 'File creation failed:')
      } else {
        await jsonOrThrow(await source.createFolder(target), 'Folder creation failed:')
      }
      setCreation(null); setCreationName('')
      await refetchWorkspace()
      if (creation === 'file') {
        await refreshOutputAfterSourceChange(target)
        // A new file is there to be written: it opens in the editor.
        if (!readOnly) pendingEditRef.current = target
        openFileAt(target)
      }
    } catch (cause) {
      if (alreadyExists(cause)) setExistsError(`A file named “${name}” already exists here.`)
      else setError(cause?.message || `Could not create that ${creation}.`)
    } finally { setBusy(false) }
  }
  async function uploadFiles(event) {
    const files = [...(event.target.files || [])]
    event.target.value = ''
    if (files.length === 0) return
    setBusy(true); setError(''); setExistsError('')
    let current = null
    try {
      for (const file of files) {
        current = file
        await jsonOrThrow(
          await source.writeBytes(joinPath(folder, file.name), await file.arrayBuffer(), null),
          `Upload of ${file.name} failed:`,
        )
      }
      await refetchWorkspace()
      await refreshOutputAfterSourceChange(
        files.length ? joinPath(folder, files[files.length - 1].name) : folder,
      )
    } catch (cause) {
      if (alreadyExists(cause) && current) {
        setExistsError(`A file named “${current.name}” already exists here.`)
        // Files before it did upload; show them.
        await refetchWorkspace().catch(() => {})
      } else setError(cause?.message || 'Could not upload that file.')
    } finally { setBusy(false) }
  }

  // Files with unsaved edits, the shown one included: the tree marks them and
  // a project's tabs show them.
  const unsavedKey = [...draftPaths, ...(dirty && selected && !draftPaths.has(selected) ? [selected] : [])].sort().join('\n')
  const unsaved = useMemo(() => new Set(unsavedKey ? unsavedKey.split('\n') : []), [unsavedKey])
  const onUnsavedChangeRef = useRef(onUnsavedChange)
  onUnsavedChangeRef.current = onUnsavedChange
  useEffect(() => { onUnsavedChangeRef.current?.(unsaved) }, [unsaved])

  const inspecting = !!selected
  const keptTyping = <KeptTyping key={`${source.id} ${typingScope}`} source={source} busy={busy} onKeep={readOnly ? null : keepTyping} />
  const selectedName = selected ? selected.split('/').pop() : ''

  const hasVersioning = !!gitStatus?.available
  const canCommit = gitTotal > 0 && !readOnly && gitStatus?.repository_scope === 'project' && !!source.commitGit
  // The conflict card's first answer is its filled button.
  const savesMine = !!remoteChange?.unsure && !remoteChange.replaced
  // The project's changes: where its history stands, Commit, and every changed
  // file with Discard. Inside a project it is the sidebar's Changes level.
  const changesBody = (
    <>
      {inProject && gitQuery.isLoading && <p className="project-finder__hint" role="status">Reading changes…</p>}
      {inProject && gitQuery.isError && <p className="project-finder__hint" role="alert">Changes are unavailable. <button type="button" onClick={() => gitQuery.refetch()}>Retry changes</button></p>}
      {inProject && gitQuery.isSuccess && !hasVersioning && <p className="project-finder__hint">Versioning isn’t available for this project.</p>}
      {gitStatus?.available && gitStatus.repository_scope === 'project' && (
        <div
          className="project-finder__history"
          title={`Project repository${gitStatus.head ? ` · ${gitStatus.head}` : ''}`}
        >
          <GitBranch size={16} aria-hidden="true" />
          <span aria-label={`${gitIdentityLabel(gitStatus)} ${gitStatus.branch ? 'branch' : 'revision'}`}>{gitIdentityLabel(gitStatus)}</span>
          {onOpenGit && <button type="button" onClick={onOpenGit}>GitHub</button>}
        </div>
      )}
      {canCommit && (
        <form className="project-finder__commit" onSubmit={commitChanges}>
          <div><input className="m-input" aria-label="What changed?" value={commitMessage} maxLength={500} placeholder="What changed?" disabled={versionBusy} onChange={event => setCommitMessage(event.target.value)} /><Button type="submit" disabled={versionBusy || !commitMessage.trim()}>{versionBusy ? 'Committing…' : 'Commit'}</Button></div>
          {String(source.id).startsWith('member:') && <small>The owner controls publishing separately.</small>}
        </form>
      )}
      {versionError && <p className="projects-error" role="alert">{versionError}</p>}
      {gitStatus?.available && (
          <div className="project-finder__change-list">
            {gitChanges.length === 0
              ? <p className="project-finder__hint">No changes since the last commit.</p>
              : <ProjectChangeTree changes={gitChanges} isActive={path => selected === path && fileView === 'changes'} onOpenFile={openChange} onDiscard={discardChanges} busy={discardBusy || versionBusy} />}
            {gitStatus.truncated && <small>Showing a partial change list.</small>}
            {discardChanges && gitChanges.length > 1 && <button type="button" className="project-finder__discard-all" disabled={discardBusy || versionBusy} onClick={() => discardChanges(gitChanges.map(change => change.path))}>Discard all changes</button>}
            {discardError && <p className="projects-error" role="alert">{discardError}</p>}
          </div>
      )}
    </>
  )
  const addMenu = !readOnly && <FilesAddMenu busy={busy} folder={folder} onCreate={kind => { setCreation(kind); setCreationName('') }} onUpload={() => uploadRef.current?.click()} />

  const explorer = inProject && explorerView === 'changes' ? (
    <div className="project-finder__explorer-scroll project-finder__changes-view">
      {versions && gitStatus?.available && gitStatus.repository_scope === 'project' && (
        <details className="project-finder__changes">
          <summary>
            <span><GitBranch size={14} aria-hidden="true" /> Since your last commit</span>
            <ChangeLineCounts {...countedLines(gitStatus.line_stats, gitTotal === 0)} />
          </summary>
          {changesBody}
        </details>
      )}
      {versions || changesBody}
    </div>
  ) : (
    <div className="project-finder__explorer-scroll">
      {overview}
      {!inspecting && keptTyping}

      {!inProject && (
        <div className="project-finder__explorer-head">
          <h2 className="project-finder__title">Files</h2>
          {slowScan && <span className="project-finder__scan" role="status">Loading…</span>}
        </div>
      )}

      {!inProject && hasVersioning && (
        <details className="project-finder__changes">
          <summary>
            <span><GitBranch size={14} aria-hidden="true" /> {onlyNewSharedFiles ? 'New files' : 'Changes'}</span>
            {onlyNewSharedFiles
              ? <span>{gitTotal} {gitTotal === 1 ? 'file' : 'files'}</span>
              : <ChangeLineCounts {...countedLines(gitStatus.line_stats, gitTotal === 0)} />}
          </summary>
          {changesBody}
        </details>
      )}
      {!inProject && gitQuery.isError && <Button size="sm" variant="outline" onClick={() => gitQuery.refetch()}>Retry changes</Button>}

      {!inProject && <div className="project-finder__bar">
        <label className="project-finder__search">
          <Search size={15} aria-hidden="true" />
          <input
            type="search"
            value={filter}
            placeholder="Filter files"
            aria-label={`Filter files in ${projectName}`}
            onChange={e => setFilter(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Escape' && filter) { e.stopPropagation(); setFilter('') }
              if (e.key === 'Enter') {
                const files = (filesQuery.data?.entries || []).filter(entry => entry.type !== 'directory')
                const first = filterMatch?.first || filterEntries(files, filter)[0]
                if (!first) return
                e.preventDefault()
                setFilter('')
                openFileAt(first.path)
              }
            }}
          />
        </label>
        {addMenu}
      </div>}
      <input ref={uploadRef} type="file" multiple hidden onChange={uploadFiles} />

      {!readOnly && creation && (
        <ProjectNameRow
          icon={creation === 'file' ? <File size={15} /> : <FolderPlus size={15} />}
          label={creation === 'file' ? `New file${folder ? ` in ${folder}` : ''}` : `New folder${folder ? ` in ${folder}` : ''}`}
          value={creationName}
          placeholder={creation === 'file' ? 'File name' : 'Folder name'}
          busy={busy}
          onChange={name => { setCreationName(name); setExistsError('') }}
          onSubmit={submitCreate}
          onCancel={() => { setCreation(null); setExistsError('') }}
        />
      )}

      {existsError && <p className="projects-error" role="alert">{existsError}</p>}
      {error && <p className="projects-error" role="alert">{error}</p>}

      <div className="project-finder__list">
        <ProjectFileTree
          rootQuery={filesQuery}
          tree={{
            source,
            filter,
            filterFolders,
            expanded,
            toggle: toggleFolder,
            selected,
            unsaved,
            readOnly,
            busy,
            gitChanges: gitStatus?.repository_scope === 'project' ? gitChanges : [],
            artifactTypes,
            excludedBuilders,
            onOpen: path => openFileAt(path),
            onRename: (entry, next) => moveEntry(entry.path, joinPath(parentPath(entry.path), next)),
            onMove: (entry, toDir, options) => moveEntry(entry.path, joinPath(toDir, entry.name), options),
            onDownload: path => downloadFile(path),
            onDelete: (path, entry) => deleteEntry(path, entry),
            onBuildAs: onBuildFile ? (path, type) => onBuildFile(path, type.id) : null,
          }}
        />
      </div>

    </div>
  )

  const editState = saveStatus({ saving, refused: Boolean(shownNotSaved), typing: dirty || unconfirmed })
  return (
    <section ref={finderRef} className={`project-finder${inProject ? ' project-finder--in-project' : ''}`} aria-label={`${projectName} workspace`} data-inspecting={inspecting || undefined}>
      {inProject && explorerNode && createPortal(<div className="project-finder-side">{explorer}</div>, explorerNode)}
      {inProject && explorerAsideNode && createPortal(explorerView === 'changes'
        ? !versions && gitTotal > 0 && <span className="project-finder__totals">{gitTotal} {gitTotal === 1 ? 'file' : 'files'} <ChangeLineCounts {...countedLines(gitStatus.line_stats, false)} /></span>
        : addMenu, explorerAsideNode)}
      <div className="project-finder__body">
        {!inProject && <div className="project-finder__explorer">{explorer}</div>}

        <div className="project-finder__pane" aria-live="polite">
          {!inspecting ? (
            <div className="project-finder__placeholder" role="status">
              <File size={38} strokeWidth={1.3} aria-hidden="true" />
              <h2>Your workspace</h2><p>Select a file to read or edit it.<br />{sourceDescription || 'Open an artifact, or start a project chat to make changes.'}</p>
            </div>
          ) : (
            <>
              <ProjectToolbar>
                {!inProject && <>
                  <BackLink to="Files" className="project-finder__pane-back" onClick={closeFileView} />
                  <strong className="project-toolbar__title" title={selected}>{selectedName}</strong>
                </>}
                {(viewCount > 1 || fileView === 'changes') && <div className="project-toolbar__group" role="group" aria-label="File view">
                  {previewable && <ToolbarButton aria-pressed={fileView === 'preview'} onClick={() => selectView('preview')}>Preview</ToolbarButton>}
                  {fileKind === 'text' && <ToolbarButton aria-pressed={fileView === 'code'} onClick={() => selectView('code')}>Code{dirty || unconfirmed ? ' •' : ''}</ToolbarButton>}
                  {gitStatus?.available && <ToolbarButton aria-pressed={fileView === 'changes'} onClick={() => selectView('changes')}>Changes</ToolbarButton>}
                </div>}
                {fileKind === 'pdf' && <PdfPages view={pdfView} />}
                {inProject && parentPath(selected) && <span className="project-toolbar__path" title={selected}>{parentPath(selected)}</span>}
                <div className="project-toolbar__end">
                  {gitDiff?.available && gitDiff.status !== 'clean' && <span className="project-toolbar__wide"><ChangeLineCounts {...countedLines({ available: true, additions: gitDiff.additions, deletions: gitDiff.deletions })} /></span>}
                  {fileView === 'changes' && (
                    <div className="project-toolbar__group project-toolbar__wide" role="group" aria-label="Diff layout">
                      {diffLayouts.map(({ id, label, Icon, checked, onClick }) => <ToolbarButton key={id} label={label} Icon={Icon} aria-pressed={checked} onClick={onClick} />)}
                    </div>
                  )}
                  {['image', 'pdf', 'binary'].includes(fileKind) && <ToolbarButton label="Download" Icon={Download} action onClick={() => downloadFile()} />}
                  {!readOnly && loaded && fileKind === 'text' && !tooLargeToEdit && !editing && (
                    <ToolbarButton action onClick={() => { setEditing(true); selectView('code') }}><Pencil size={13} aria-hidden="true" /> Edit</ToolbarButton>
                  )}
                  {fileKind === 'text' && editing && (
                    <>
                      {peers.length > 0 && (
                        <span className="project-source-editor__peers" aria-label={`Also here: ${peers.map(peer => peer.name).join(', ')}`}>
                          {peers.map(peer => (
                            <span key={peer.actor} title={peer.name} style={{ '--peer-color': peerColor(peer.actor) }}>{peer.name}</span>
                          ))}
                        </span>
                      )}
                      <span className="project-source-editor__state" role="status" title={editState}>{editState}</span>
                      <ToolbarButton action disabled={saving} onClick={() => void saveFile({ finish: true })}>Done</ToolbarButton>
                    </>
                  )}
                  {fileView === 'changes' && <ToolbarActions actions={diffLayouts.map(layout => ({ ...layout, inMenu: true }))} />}
                </div>
              </ProjectToolbar>
              {fileError && <p className="projects-error" role="alert">{fileError}</p>}
              {shownNotSaved?.held && source.saveHeld ? (
                <div className="project-finder__conflict" role="alert">
                  <div>
                    <strong>Typing in this file isn’t saved yet</strong>
                    <span>There’s no room left for collaborators’ changes, so what was typed here together is kept but not in the file. Saving puts it in the file as your change.</span>
                  </div>
                  <div>
                    <Button size="sm" disabled={savingHeld} onClick={() => void saveHeld()}>{savingHeld ? 'Saving…' : 'Save it now'}</Button>
                  </div>
                </div>
              ) : shownNotSaved && (
                <p className="projects-error" role="alert">
                  {shownNotSaved.message} {shownNotSaved.held
                    ? 'What was typed here together is kept and saved once it can be. Anything you type now stays here and is saved as your own after that.'
                    : shownNotSaved.offline
                      ? source.changes
                        ? 'Your text is still here and saves by itself when the connection is back. Keep this page open until it says Saved.'
                        : 'Your text is still here. When the connection is back, this checks whether it was saved and asks you if it wasn’t. Keep this page open until it says Saved.'
                      : 'Your text is still here: keep typing or press Done to try again.'}
                </p>
              )}
              {keptTyping}
              {remoteChange && (
                <div className="project-finder__conflict" role="alert">
                  <div>
                    <strong>{remoteChange.deleted ? 'This file was removed elsewhere' : remoteChange.notText ? 'This file was replaced elsewhere' : remoteChange.replaced ? 'Another file may have this name now' : remoteChange.unsure ? 'Your last save may not have arrived' : 'This file changed elsewhere'}</strong>
                    <span>{remoteChange.deleted
                      ? 'Your text is still here. Keep it as a new file, or close it.'
                      : remoteChange.notText
                        ? 'It is no longer a text file, so your text was not saved over it. Keep it as a new file, or load the latest version.'
                        : remoteChange.replaced
                          ? 'The file you were typing in was renamed or removed, so nothing was saved over the one that is here now. Keep your text as a new file, or load the latest version.'
                          : remoteChange.unsure
                            ? 'Your last save got no answer, and the file holds different text. Save yours over it, keep it as a new file, or load the latest version.'
                            : 'The same lines changed elsewhere, so your text was not saved over them. Keep it as a new file, or load the latest version.'}</span>
                  </div>
                  <div>
                    {savesMine && (
                      <Button size="sm" disabled={busy || saving} onClick={saveMine}>Save mine</Button>
                    )}
                    <Button size="sm" variant={savesMine ? 'outline' : 'filled'} disabled={busy || saving} onClick={() => void saveConflictCopy()}>
                      Keep as a new file
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy || saving}
                      onClick={() => {
                        if (!remoteChange.deleted) {
                          void loadLatest()
                          return
                        }
                        choiceMade(selected)
                        setEditing(false)
                        forgetRemoved(selected)
                      }}
                    >
                      {remoteChange.deleted ? 'Close file' : 'Load latest'}
                    </Button>
                  </div>
                </div>
              )}
              {tooLargeToEdit && !editing && fileView === 'preview' && (
                <p className="project-finder__notice" role="status">This file is too large to edit here. Download it to change it.</p>
              )}
              <div className="project-finder__surface">
                {fileView === 'changes' ? <ProjectFileDiff query={gitDiffQuery} changed={checkSelectedGitChange && gitDiff?.status !== 'clean'} dirty={dirty} layout={diffLayout} /> : fileLoading && fileKind === 'none' ? (
                  <div className="project-document__empty" role="status"><p>Opening file…</p></div>
                ) : fileKind === 'text' ? (
                  csvLike && fileView === 'preview' && !plainView ? (
                    <div className="project-sheet" data-editing={editing || undefined}>
                      {editing && <div className="project-sheet__toolbar" role="toolbar" aria-label="Spreadsheet actions">
                        <Button size="sm" variant="outline" onClick={appendCsvRow}><Plus size={14} aria-hidden="true" /> Row</Button>
                        <Button size="sm" variant="outline" onClick={appendCsvColumn}><Plus size={14} aria-hidden="true" /> Column</Button>
                        <span>{csvRows.length > 1 ? `${csvRows.length - 1} rows` : 'No data rows'}</span>
                      </div>}
                      <div className="project-sheet__scroll">
                        <table aria-label={`${selectedName} spreadsheet`}>
                          <thead><tr>{(csvRows[0] || ['']).map((cell, columnIndex) => <th key={columnIndex}>{editing ? <input aria-label={`Column ${columnIndex + 1} heading`} value={cell} onChange={event => updateCsv(0, columnIndex, event.target.value)} /> : cell || `Column ${columnIndex + 1}`}</th>)}</tr></thead>
                          <tbody>{csvRows.slice(1).map((row, rowOffset) => <tr key={rowOffset}>{row.map((cell, columnIndex) => <td key={columnIndex}>{editing ? <input aria-label={`Row ${rowOffset + 1}, column ${columnIndex + 1}`} value={cell} onChange={event => updateCsv(rowOffset + 1, columnIndex, event.target.value)} /> : cell}</td>)}</tr>)}</tbody>
                        </table>
                      </div>
                    </div>
                  ) : markdownLike && fileView === 'preview' && editing && !plainView ? (
                    <div className="project-finder__live-edit">
                      <section className="project-finder__live-code" aria-label="Markdown editor">
                        <span>Markdown</span>
                        <CodeEditor key={selected} ext={extensionOf(selected)} narrow={narrow} label={`Edit ${selected}`} value={content} spellCheck onChange={editorChanged} onSave={() => void saveFile()} live={liveDocument} />
                      </section>
                      <section className="project-finder__live-preview" aria-label="Live reading preview">
                        <span>Reading view</span>
                        <ProjectMarkdown key={selected} projectId={projectId} path={selected} text={content} readFile={source.readFile} onOpenFile={openFileAt} />
                      </section>
                    </div>
                  ) : markdownLike && fileView === 'preview' ? (
                    <ProjectMarkdown key={selected} projectId={projectId} path={selected} text={content} readFile={source.readFile} onOpenFile={openFileAt} />
                  ) : htmlLike && fileView === 'preview' && editing && !plainView ? (
                    <div className="project-finder__live-edit">
                      <section className="project-finder__live-code" aria-label="Source editor">
                        <span>Source</span>
                        <CodeEditor key={selected} ext={extensionOf(selected)} narrow={narrow} label={`Edit ${selected}`} value={content} onChange={editorChanged} onSave={() => void saveFile()} live={liveDocument} />
                      </section>
                      <section className="project-finder__live-preview" aria-label="Live preview">
                        <span>Live preview</span>
                        {htmlPreviewError
                          ? <p role="alert">{htmlPreviewError}</p>
                          : <ProjectPreviewFrame projectId={projectId} sourcePath={selected} title={`${selected} live preview`} srcDoc={htmlPreview} />}
                      </section>
                    </div>
                  ) : htmlLike && fileView === 'preview' ? (
                    <div className="project-preview">
                      <p>Live preview of your files. Artifacts update when you build.</p>
                      {htmlPreviewError
                        ? <div className="project-document__empty" role="alert"><p>{htmlPreviewError}</p></div>
                        : <ProjectPreviewFrame projectId={projectId} sourcePath={selected} title={`${selected} preview`} srcDoc={htmlPreview} />}
                    </div>
                  ) : editing ? (
                    <CodeEditor key={selected} ext={extensionOf(selected)} narrow={narrow} label={`Edit ${selected}`} value={content} onChange={editorChanged} onSave={() => void saveFile()} live={liveDocument} />
                  ) : (
                    <div className="project-finder__code">
                      <p className="project-source-editor__scroll-hint">Scroll sideways to see long lines</p>
                      {windowed && (
                        <p className="project-finder__notice" role="status">
                          Large file — showing lines 1–{codeWindow.shownLines.toLocaleString()} of {codeWindow.totalLines.toLocaleString()}. {tooLargeToEdit ? 'It is too large to edit here. ' : ''}{readOnly || tooLargeToEdit ? 'Download' : 'Edit or download'} to see all of it.
                        </p>
                      )}
                      <div className={`project-finder__code-body${windowed || codeLike ? ' project-finder__code-body--numbered' : ''}`}>
                        {(windowed || codeLike) && (
                          <CodeGutter count={codeWindow.shownLines} changedLines={changedLines} />
                        )}
                        {highlighted
                          ? <pre className="hljs"><code dangerouslySetInnerHTML={{ __html: highlighted }} /></pre>
                          : <pre><code>{codeWindow?.text ?? content}</code></pre>}
                      </div>
                    </div>
                  )
                ) : fileKind === 'image' ? (
                  <div className="project-preview project-preview--asset">
                    <button type="button" className="project-finder__image-btn" onClick={() => setLightboxOpen(true)} aria-label={`Zoom ${selectedName}`}>
                      <img src={objectUrl || ''} alt={`Preview of ${selected}`} />
                    </button>
                  </div>
                ) : fileKind === 'pdf' ? (
                  <ProjectPdfPreview data={pdfData} title={selected} view={pdfView} />
                ) : fileKind === 'binary' ? (
                  <div className="project-document__empty"><File size={42} strokeWidth={1.4} /><h2>Preview unavailable</h2><p>This file is preserved as-is and can be downloaded.</p><Button variant="outline" onClick={() => downloadFile()}>Download</Button></div>
                ) : fileKind === 'error' ? (
                  <div className="project-document__empty" role="alert"><File size={42} strokeWidth={1.4} /><h2>Couldn’t open this file</h2><p>{fileError || 'The file may have moved or become unavailable.'}</p></div>
                ) : (
                  <div className="project-document__empty" role="status"><p>Opening file…</p></div>
                )}
              </div>
            </>
          )}
        </div>
      </div>

      {lightboxOpen && objectUrl && <PanePortal>
        <ImageLightbox src={objectUrl} alt={selectedName} onClose={() => setLightboxOpen(false)} />
      </PanePortal>}
    </section>
  )
}

// A new file's or upload's write found a file already at that name: the
// server answers it as a revision conflict against "no file" (expected null).
export function alreadyExists(cause) {
  return cause?.code === 'file_revision_conflict' && cause?.detail?.expected_revision == null
}

// Line counts worth showing. A clean tree reads "+0"; changes that count no
// lines (new empty or binary files) show none rather than "+0".
function countedLines(stats, clean = false) {
  if (clean) return { additions: 0, deletions: 0 }
  return stats?.available && (stats.additions > 0 || stats.deletions > 0) ? stats : {}
}

// The "+" beside the filter: a new file or folder in the current folder, or uploads.
function FilesAddMenu({ busy, folder, onCreate, onUpload }) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef(null)
  const close = useCallback(() => setOpen(false), [])
  usePopoverDismiss(open, rootRef, close)
  const { menuRef, onKeyDown } = useMenuKeys(open, close)
  const where = folder ? ` in ${folder}` : ''
  const items = [
    { id: 'file', label: `New file${where}`, Icon: FileText, onClick: () => onCreate('file') },
    { id: 'folder', label: `New folder${where}`, Icon: FolderPlus, onClick: () => onCreate('folder') },
    { id: 'upload', label: `Upload files${folder ? ` to ${folder}` : ''}`, Icon: Upload, onClick: onUpload },
  ]
  return (
    <div ref={rootRef} className="project-finder__add">
      <button type="button" className="project-finder__tool" aria-label={`Add to Files${where}`} title="Add" aria-haspopup="menu" aria-expanded={open} disabled={busy} onClick={() => setOpen(value => !value)}>
        <Plus size={16} aria-hidden="true" />
      </button>
      {open && (
        <div ref={menuRef} className="project-finder__add-menu" role="menu" aria-label="Add to Files" onKeyDown={onKeyDown}>
          {items.map(({ id, label, Icon, onClick }) => (
            <button key={id} type="button" role="menuitem" onClick={() => { setOpen(false); onClick() }}>
              <Icon size={16} aria-hidden="true" /><span>{label}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

function CodeGutter({ count, changedLines }) {
  return (
    <pre className="project-finder__gutter" aria-hidden="true">
      {Array.from(changedLines)
        .filter(line => line > 0 && line <= count)
        .map(line => (
          <span key={line} className="project-finder__gutter-mark" style={{ '--line-index': line - 1 }} />
        ))}
      {lineNumbersFor(count)}
    </pre>
  )
}
