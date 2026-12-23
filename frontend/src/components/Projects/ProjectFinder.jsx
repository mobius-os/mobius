import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import DOMPurify from 'dompurify'
import { Marked } from 'marked'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import File from 'lucide-react/dist/esm/icons/file.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import FolderPlus from 'lucide-react/dist/esm/icons/folder-plus.mjs'
import GitBranch from 'lucide-react/dist/esm/icons/git-branch.mjs'
import GitCommitHorizontal from 'lucide-react/dist/esm/icons/git-commit-horizontal.mjs'
import Pencil from 'lucide-react/dist/esm/icons/pencil.mjs'
import Columns2 from 'lucide-react/dist/esm/icons/columns-2.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import Rows2 from 'lucide-react/dist/esm/icons/rows-2.mjs'
import Search from 'lucide-react/dist/esm/icons/search.mjs'
import Upload from 'lucide-react/dist/esm/icons/upload.mjs'
import ProjectChangeDiff, { ChangeLineCounts, ProjectFileDiff } from './ProjectChangeDiff.jsx'
import ProjectFileTree, { CODE_EXTS, ProjectNameRow, entryIcon, extensionOf } from './ProjectFileTree.jsx'
import { useProjectFileIndex } from './ProjectSearch.jsx'
import { api, jsonOrThrow } from '../../api/client.js'
import {
  keepProjectVersion, projectDocumentToken, projectDocumentUrl, renewProjectDocumentToken, writeProjectFile,
} from '../../api/projectFiles.js'
import { mergeText } from '../../lib/textMerge.js'
import { saveFailure, saveStatus, saveTypedText, takeInNewerText, textRevision } from '../../lib/projectTextSave.js'
import { saveDraftCopy } from '../../lib/draftCopy.js'
import { heldTyping } from '../../lib/heldTyping.js'
import { peerColor } from '../../lib/peerColor.js'
import CodeEditor from './CodeEditor.jsx'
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
  canInitializeProjectGit,
  gitChangeCount,
  gitIdentityLabel,
  gitStatusPresentation,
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
import ProjectPdfPreview from './ProjectPdfPreview.jsx'
import ImageLightbox from '../ChatView/markdown/ImageLightbox.jsx'
import PanePortal from '../ui/PanePortal.jsx'
import ProjectPreviewFrame from './ProjectPreviewFrame.jsx'
import { highlightCode } from '../ChatView/markdown/highlight.js'
import { saveBlobAs } from '../../lib/saveFile.js'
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
const PROJECT_MARKDOWN = new Marked({ gfm: true, breaks: false })
const DIFF_LAYOUT_KEY = 'mobius:project-diff-layout'

function readDiffLayout() {
  try { return localStorage.getItem(DIFF_LAYOUT_KEY) === 'unified' ? 'unified' : 'split' } catch { return 'split' }
}

// Saved changes read as chosen here; until then a narrow Finder (a phone),
// where two columns would cut off the new text, reads them inline, and a
// wide one as last remembered.
export function diffLayoutFor({ chosen, remembered, narrow }) {
  return chosen ?? (narrow ? 'unified' : remembered)
}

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
  // tabs, and the explorer draws into the project's sidebar (`explorerNode`).
  // Moves, deletes and unsaved edits are reported so the tabs follow them.
  // Without `onOpenFile` the Finder is a page of its own: the tree beside the
  // one file it shows (a shared project, an app's source).
  file = null,
  onOpenFile = null,
  openFiles = null,
  explorerNode = null,
  onFilesMoved,
  onFilesRemoved,
  onUnsavedChange,
  // Inside a project, which level the sidebar shows: the tree ('files') or
  // the project's changes ('changes').
  explorerView = 'files',
  // Opens the project's finder (file names and text inside files).
  onSearch = null,
}) {
  const inProject = !!onOpenFile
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
    initGit: () => api.projects.initGit(projectId),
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
    dropDrafts(path => !open.has(path))
  }, [dropDrafts, openFilesKey])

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
    heldRef.current.moved(from, to)
    unansweredRef.current = Object.fromEntries(Object.entries(unansweredRef.current)
      .map(([path, save]) => [movedPath(path, from, to), save]))
    choicesRef.current = Object.fromEntries(Object.entries(choicesRef.current)
      .map(([path, card]) => [movedPath(path, from, to), card]))
    if (inProject) onFilesMoved?.(from, to)
    else setOwnSelected(current => (current ? movedPath(current, from, to) : current))
  }, [inProject, onFilesMoved, setDrafts])

  const followMoveRef = useRef(followMove)
  followMoveRef.current = followMove

  // A deleted file or folder closes what was open inside it.
  const forgetRemoved = useCallback(path => {
    dropDrafts(draft => isAtOrUnder(draft, path))
    heldRef.current.removed(path)
    if (inProject) onFilesRemoved?.(path)
    else setOwnSelected(current => (current && isAtOrUnder(current, path) ? null : current))
  }, [dropDrafts, inProject, onFilesRemoved])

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
    choicesRef.current = {}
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
  // Saved changes read side by side or inline; the choice is remembered.
  const [rememberedDiffLayout] = useState(readDiffLayout)
  const [chosenDiffLayout, setChosenDiffLayout] = useState(null)
  const setDiffLayout = layout => {
    setChosenDiffLayout(layout)
    try { localStorage.setItem(DIFF_LAYOUT_KEY, layout) } catch { /* the choice lasts this visit */ }
  }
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
  const dirty = fileKind === 'text' && editing && content !== baseline
  liveFileRef.current = { selected, dirty, editing, revision, content, baseline }
  const savingRef = useRef(false)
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
  useEffect(() => { setNotSaved(null); failedTextRef.current = null }, [selected])
  // Per file: the last save, when no answer to it came. It may have landed,
  // so the next save settles it before anything newer is merged with this
  // typing (lib/projectTextSave.js).
  const unansweredRef = useRef({})
  // The newest project change this page has heard of (the poll below).
  const changesCursorRef = useRef(null)
  // Only a choice can go on (a save's `choice`, lib/projectTextSave.js), kept
  // per file with its typing: nothing saves that file, by itself, on Done or
  // on leaving it, until the choice is made.
  const choicesRef = useRef({})
  const askChoice = useCallback((path, card) => {
    choicesRef.current[path] = card
    delete unansweredRef.current[path]
    setNotSaved(current => (current?.held ? current : null))
    setRemoteChange(card)
  }, [])
  const choiceMade = useCallback(path => {
    if (choicesRef.current[path]) liveOffRef.current.delete(path)
    delete choicesRef.current[path]
    delete typedFromRef.current[path]
    setRemoteChange(null)
  }, [])

  // Per file with unsaved typing that replaced someone else's lines when it
  // took their edit in: the revision (and text) that typing started from.
  // Every save sends it, so the server checks the combination against the
  // edit it replaced and records a clash, telling the person whose lines were
  // replaced, rather than silently overwriting them. Typing that combined
  // cleanly continues from the newer version instead. Cleared once saved.
  const typedFromRef = useRef({})
  const noteTypedFrom = useCallback((path, typedRevision, text) => {
    if (path && typedRevision && !typedFromRef.current[path]) typedFromRef.current[path] = { revision: typedRevision, text }
  }, [])

  // Write typed text into the file, combined with anything that reached it
  // meanwhile (lib/projectTextSave.js). Resolves to { saved, revision }.
  const persistText = useCallback(async (path, text, base, baseRevision) => {
    heldRef.current.check(path)
    if (choicesRef.current[path]) throw Object.assign(new Error('This file waits for a choice.'), { choice: choicesRef.current[path] })
    const typedFrom = typedFromRef.current[path] || (baseRevision ? { revision: baseRevision, text: base } : null)
    try {
      const result = await saveTypedText(source, { path, text, base, baseRevision, typedFrom, since: changesCursorRef.current, unanswered: unansweredRef.current[path] })
      if (typedFromRef.current[path] === typedFrom) delete typedFromRef.current[path]
      delete unansweredRef.current[path]
      return result
    } catch (cause) {
      if (cause?.unanswered) unansweredRef.current[path] = cause.unanswered
      else delete unansweredRef.current[path]
      if (cause?.choice) choicesRef.current[path] = cause.choice
      throw cause
    }
  }, [source])

  // A file left with typing not yet saved keeps it as a draft (shown again on
  // return) and saves it in the background like any other typing. The saved
  // change then shows in the changes list (and, for an app, as unpublished).
  const saveDraftInBackground = useCallback((path, draft) => {
    void persistText(path, draft.content, draft.baseline, draft.revision).then(() => {
      if (draftsRef.current[path] === draft) dropDrafts(candidate => candidate === path)
      void queryClient.invalidateQueries({ queryKey: source.gitStatusKey() })
    }).catch(() => { /* kept as a draft; showing the file again saves it again, or asks */ })
  }, [dropDrafts, persistText, queryClient, source])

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
    if (liveUpRef.current && liveUpRef.current === liveFileRef.current?.selected) setBaseline(text)
  }, [])
  // Co-editing ended. Typing it could not get confirmed goes the ordinary
  // way, which combines it with the file line by line (typing the server did
  // accept is already in the file, so it combines as the same change). With
  // access ended too, that save's refusal is what tells the person, rather
  // than the typing quietly showing as saved.
  // Held (`held`): the session keeps the typing it took (the handoff's
  // base) and this editor's typing on top stays unsaved until that is in
  // the file. A clash on joining means the session held nothing (it says
  // so before its text).
  const liveEnded = useCallback(async (path, handoff) => {
    if (liveUpRef.current === path) liveUpRef.current = null
    if (handoff.reason === 'unavailable' || handoff.reason === 'ended') liveOffRef.current.add(path)
    if (handoff.reason === 'conflict') heldRef.current.release(path)
    if (handoff.reason === 'held') {
      heldRef.current.hold(path, handoff.message)
      setNotSaved({ path, message: handoff.message, held: true })
    }
    if (handoff.mounted) setLivePending(false)
    // The base is only what this editor's typing merges with; whether the
    // session still holds its typing is the session's to say (heldTyping.js).
    const baseRevision = await textRevision(handoff.base)
    if (handoff.base === handoff.text && !handoff.mounted) return
    if (handoff.mounted && liveFileRef.current?.selected === path) {
      setContent(handoff.text); setBaseline(handoff.base); setRevision(baseRevision)
      return
    }
    if (!handoff.pending) return
    const draft = { content: handoff.text, baseline: handoff.base, revision: baseRevision }
    setDrafts(current => ({ ...current, [path]: draft }))
    saveDraftInBackground(path, draft)
  }, [saveDraftInBackground, setDrafts])
  const liveDocument = !readOnly && source.documentUrl && selected && !liveOffRef.current.has(selected)
    ? {
        url: source.documentUrl,
        token: projectDocumentToken,
        renewToken: renewProjectDocumentToken,
        path: selected,
        opened: baseline,
        onUp: text => {
          liveUpRef.current = selected
          heldRef.current.release(selected)
          delete unansweredRef.current[selected]
          if (liveFileRef.current?.selected !== selected) return
          delete choicesRef.current[selected]
          setContent(text); setBaseline(text); setRemoteChange(null); setNotSaved(null)
        },
        onPending: pending => { if (liveUpRef.current === selected) setLivePending(pending) },
        onPeers: list => {
          if (liveFileRef.current?.selected !== selected) return
          setPeers([...new Map(list.map(peer => [peer.actor, peer])).values()])
        },
        onDetach: () => {
          if (liveUpRef.current === selected) liveUpRef.current = null
          setLivePending(false)
          setPeers([])
        },
        onEnd: handoff => { void liveEnded(selected, handoff) },
      }
    : null
  const unconfirmed = livePending && liveUpRef.current === selected
  const shownNotSaved = notSaved?.path === selected && fileKind === 'text' ? notSaved : null

  const pendingEditRef = useRef(null)
  const loadedFileRef = useRef(null)

  // An artifact request enters the editor in a kept tab; a draft in the shown
  // tab stays with its own tab.
  useEffect(() => {
    const requestedPath = typeof requestedFile === 'string' ? requestedFile : requestedFile?.path
    if (!requestedPath) return
    pendingEditRef.current = requestedPath
    setViewSelection({ sourceId: source.id, path: requestedPath, mode: 'code' })
    onRequestedFileHandled?.()
    if (selected === requestedPath && loadedFileRef.current === requestedPath) {
      if (!readOnly && fileKind === 'text' && !windowed) setEditing(true)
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
  const diffLayout = diffLayoutFor({ chosen: chosenDiffLayout, remembered: rememberedDiffLayout, narrow })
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
  const codeLike = selected && CODE_EXTS.has(extensionOf(selected))
  const htmlLike = selected && ['html', 'htm'].includes(extensionOf(selected))
  const markdownLike = selected && ['md', 'markdown'].includes(extensionOf(selected))
  const csvLike = selected && extensionOf(selected) === 'csv'
  const markdownPreview = useMemo(() => {
    if (fileKind !== 'text' || !markdownLike) return ''
    return DOMPurify.sanitize(String(PROJECT_MARKDOWN.parse(content) || ''))
  }, [content, fileKind, markdownLike])
  const csvRows = useMemo(
    () => (fileKind === 'text' && csvLike && !windowed ? parseProjectCsv(content) : []),
    [content, csvLike, fileKind, windowed],
  )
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
    if (previous?.selected && previous.selected !== selected && previous.dirty && previous.selected !== settled
      && (!openFilesRef.current || openFilesRef.current.includes(previous.selected))) {
      const draft = { content: previous.content, baseline: previous.baseline, revision: previous.revision }
      setDrafts(current => ({ ...current, [previous.selected]: draft }))
      saveDraftInBackground(previous.selected, draft)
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
    const draft = draftsRef.current[selected]
    if (draft) {
      dropDrafts(path => path === selected)
      setContent(draft.content); setBaseline(draft.baseline); setRevision(draft.revision)
      setFileKind('text'); setEditing(true); setFileError('')
      setPdfData(null); replaceObjectUrl(null)
      const choice = choicesRef.current[selected]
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
    delete unansweredRef.current[selected]
    delete choicesRef.current[selected]
    const controller = new AbortController()
    let active = true
    loadedFileRef.current = null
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
          if (!active) return
          setContent(data.content); setBaseline(data.content); setFileKind('text')
          loadedFileRef.current = selected
          if (pendingEditRef.current === selected) {
            if (!readOnly && !windowedCode(data.content, WINDOW_CHARS).windowed) setEditing(true)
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
  }, [source, selected, replaceObjectUrl, readOnly, dropDrafts, setDrafts, saveDraftInBackground])
  // Recorded after the effect above runs, so a switch still sees the file
  // being left.
  useEffect(() => { shownRef.current = { selected, dirty, content, baseline, revision } })

  // `replacing`: the text the person chose to give up for the file as it is
  // now. Typing added while it was read was not part of that choice, so the
  // choice then stays open.
  const refreshSelectedFromRemote = useCallback(async ({ replacing = null, change = null } = {}) => {
    const force = replacing !== null
    const typedSince = () => force && liveFileRef.current.content !== replacing
    const snapshot = liveFileRef.current
    if (!snapshot?.selected) return
    const selectedAtStart = snapshot.selected
    const heldAtStart = heldRef.current.readStarts(selectedAtStart)
    const res = await source.readFile(selectedAtStart)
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
    const type = res.headers.get('content-type') || ''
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
      if (hold === 'released') {
        failedTextRef.current = null
        setNotSaved(current => (current?.path === selectedAtStart && current.held ? null : current))
      }
      // Still held: the file lacks the session's typing this editor's text
      // sits on, so taking the file in now would read as that typing removed.
      // The read that finds the hold ended takes it in.
      if (hold === 'held' && !force) return
      // Still waiting for a choice: between the typing and the file as it is now.
      const choice = choicesRef.current[selectedAtStart]
      if (choice && (!force || typedSince())) {
        askChoice(selectedAtStart, { content: data.content, revision: nextRevision, unsure: choice.unsure, replaced: choice.replaced })
        return
      }
      if (!force && nextRevision === liveFileRef.current?.revision) return
      // A save in flight settles this itself (persistText combines on conflict).
      if (!force && savingRef.current) return
      // What this read found may be this editor's own save, with or without
      // someone's edit on top: settle that save before merging anything.
      if (!force && unansweredRef.current[selectedAtStart]) {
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
      delete unansweredRef.current[selectedAtStart]
      setContent(data.content)
      setBaseline(data.content)
      setFileKind('text')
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
    if (liveFileRef.current?.selected !== selectedAtStart) return
    if (typedSince() || (!force && (liveFileRef.current.dirty || choicesRef.current[selectedAtStart]))) {
      // No longer text, with typing not saved yet: a save in flight finds
      // that out itself; otherwise ask now.
      if (!savingRef.current) askChoice(selectedAtStart, { notText: true })
      return
    }
    const isPdf = blob.type === 'application/pdf' || selectedAtStart.toLowerCase().endsWith('.pdf')
    if (isPdf) {
      replaceObjectUrl(null)
      setPdfData(new Uint8Array(await blob.arrayBuffer()))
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
    delete unansweredRef.current[selectedAtStart]
    setContent('')
    setBaseline('')
    setRevision(nextRevision)
    if (force) setEditing(false)
  }, [askChoice, choiceMade, noteTypedFrom, replaceObjectUrl, source])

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

  async function initializeVersioning() {
    if (!source.initGit || versionBusy) return
    setVersionBusy(true); setVersionError('')
    try {
      await jsonOrThrow(await source.initGit(), 'Versioning failed:')
      await refetchWorkspace()
    } catch (cause) {
      setVersionError(cause?.message || 'Could not start versioning.')
    } finally { setVersionBusy(false) }
  }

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
    // Text put back as it was still has an unanswered save to settle.
    if (!dirty && !unansweredRef.current[path]) {
      setNotSaved(current => (current?.held ? current : null))
      if (finish) setEditing(false)
      return
    }
    const text = content
    savingRef.current = true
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
      window.clearTimeout(afterSaveTimer.current)
      afterSaveTimer.current = window.setTimeout(() => {
        void refetchWorkspace()
        void refreshOutputAfterSourceChange(path, { typing: true })
        // A change that landed while this save was in flight shows up now.
        void refreshSelectedFromRemote().catch(() => {})
      }, AFTER_SAVE_MS)
    } catch (cause) {
      if (cause?.code === 'file_moved') followMove(path, cause.movedTo)
      else if (cause?.choice) {
        if (liveFileRef.current?.selected === path) askChoice(path, cause.choice)
      }
      else {
        failedTextRef.current = text
        setNotSaved({ path, ...saveFailure(cause), held: cause?.code === 'held' })
      }
    } finally {
      savingRef.current = false
      setSaving(false)
    }
  }

  // No Save button: typing saves itself shortly after each pause.
  useEffect(() => {
    if (!dirty || busy || saving || remoteChange || content === failedTextRef.current) return undefined
    const timer = window.setTimeout(() => { void saveFile() }, AUTOSAVE_MS)
    return () => window.clearTimeout(timer)
    // saveFile reads the current render's state; the timer restarts with it,
    // and once held typing lands (notSaved clears).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dirty, busy, saving, remoteChange, content, notSaved])
  useEffect(() => () => window.clearTimeout(afterSaveTimer.current), [])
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

  async function saveConflictCopy() {
    if (!selected || busy || saving) return
    setBusy(true); setError('')
    try {
      const original = selected
      const copied = { content, revision: await textRevision(content) }
      const target = await saveDraftCopy(selected, async path => {
        await jsonOrThrow(await source.writeFile(path, content, null), 'Draft copy failed:')
      })
      const removed = !!remoteChange?.deleted
      await refetchWorkspace()
      await refreshOutputAfterSourceChange(target)
      // The copy holds the draft now: the original's tab reloads the shared
      // version, or closes when that file is gone.
      settledRef.current = original
      // Typing added while the copy was made goes on in the copy.
      const live = liveFileRef.current
      if (live?.selected === original && live.content !== copied.content) {
        setDrafts(current => ({ ...current, [target]: { content: live.content, baseline: copied.content, revision: copied.revision } }))
      }
      choiceMade(original)
      openFileAt(target)
      if (removed) forgetRemoved(original)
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
    setContent(serializeProjectCsv(rows, { bom: content.startsWith('\uFEFF') }))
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
  const selectedName = selected ? selected.split('/').pop() : ''

  const hasVersioning = gitStatus?.available || (!readOnly && gitQuery.isSuccess && canInitializeProjectGit(gitStatus))
  const canCommit = gitTotal > 0 && !readOnly && gitStatus?.repository_scope === 'project' && !!source.commitGit
  // The project's changes: where its history stands, Commit, and every changed
  // file with Discard. Inside a project it is the sidebar's Changes level.
  const changesBody = (
    <>
      {inProject && gitQuery.isLoading && <p className="project-finder__hint" role="status">Reading changes…</p>}
      {inProject && gitQuery.isError && <p className="project-finder__hint" role="alert">Changes are unavailable. <button type="button" onClick={() => gitQuery.refetch()}>Retry changes</button></p>}
      {inProject && gitQuery.isSuccess && !hasVersioning && <p className="project-finder__hint">Versioning isn’t available for this project.</p>}
      <div className="project-finder__git-controls">
        {gitStatus?.available && !canInitializeProjectGit(gitStatus) && (
          <div
            className="project-finder__git-summary"
            title={`${gitStatus.repository_scope === 'project' ? 'Project repository' : 'Shared Möbius repository, scoped to this project'}${gitStatus.head ? ` · ${gitStatus.head}` : ''}`}
            aria-label={`${gitIdentityLabel(gitStatus)} ${gitStatus.branch ? 'branch' : 'revision'}, ${gitTotal ? `${gitTotal} changed ${gitTotal === 1 ? 'file' : 'files'}` : 'clean'}`}
          >
            <GitBranch size={13} aria-hidden="true" />
            <span>{gitIdentityLabel(gitStatus)}</span>
          </div>
        )}
        {inProject && gitStatus?.available && !onlyNewSharedFiles && <ChangeLineCounts {...countedLines(gitStatus.line_stats, gitTotal === 0)} />}
        {!readOnly && gitQuery.isSuccess && canInitializeProjectGit(gitStatus) && source.initGit && (
          <button
            type="button"
            className="project-finder__version-action"
            disabled={versionBusy}
            title={gitStatus?.repository_scope === 'shared' ? 'Create an independent repository for this project' : undefined}
            onClick={initializeVersioning}
          >
            <GitBranch size={13} aria-hidden="true" /> {versionBusy ? 'Starting…' : 'Start versioning'}
          </button>
        )}
        {onOpenGit && <button type="button" className="project-finder__version-action" onClick={onOpenGit}>GitHub</button>}
      </div>
      {canCommit && (
        <form className="project-finder__commit" onSubmit={commitChanges}>
          <label htmlFor={`project-commit-${source.id}`}><GitCommitHorizontal size={13} aria-hidden="true" /> Commit changes</label>
          <div><input id={`project-commit-${source.id}`} value={commitMessage} maxLength={500} placeholder="What changed?" disabled={versionBusy} onChange={event => setCommitMessage(event.target.value)} /><button type="submit" disabled={versionBusy || !commitMessage.trim()}>{versionBusy ? 'Committing…' : 'Commit locally'}</button></div>
          {String(source.id).startsWith('member:') && <small>The owner controls publishing separately.</small>}
        </form>
      )}
      {versionError && <p className="projects-error" role="alert">{versionError}</p>}
      {onlyNewSharedFiles && <ChangeLineCounts {...gitStatus.line_stats} />}
      {gitStatus?.available && (
        <>
          <div className="project-finder__section-label">Changed files <span>{gitTotal}</span></div>
          <div className="project-finder__change-list">
            {gitChanges.length === 0
              ? <p className="project-finder__hint">No changes since the last commit.</p>
              : gitChanges.map(change => (
                <ProjectChangeDiff key={change.path} change={change} active={selected === change.path && fileView === 'changes'} onOpenFile={openChange} onDiscard={discardChanges} busy={discardBusy || versionBusy} />
              ))}
            {gitStatus.truncated && <small>Showing a partial change list.</small>}
            {discardChanges && gitChanges.length > 1 && <button type="button" className="project-finder__discard-all" disabled={discardBusy || versionBusy} onClick={() => discardChanges(gitChanges.map(change => change.path))}>Discard all changes</button>}
            {discardError && <p className="projects-error" role="alert">{discardError}</p>}
          </div>
        </>
      )}
    </>
  )

  const explorer = inProject && explorerView === 'changes' ? (
    <div className="project-finder__explorer-scroll project-finder__changes-view">{changesBody}</div>
  ) : (
    <div className="project-finder__explorer-scroll">
      {overview}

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
      {!inProject && gitQuery.isError && <button type="button" onClick={() => gitQuery.refetch()}>Retry changes</button>}

      <div className="project-finder__bar">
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
        {onSearch && <button type="button" className="project-finder__tool" aria-label="Search file names and text (Ctrl+P)" title="Search file names and text (Ctrl+P)" onClick={onSearch}><Search size={15} aria-hidden="true" /></button>}

        {!readOnly && <FilesAddMenu busy={busy} folder={folder} onCreate={kind => { setCreation(kind); setCreationName('') }} onUpload={() => uploadRef.current?.click()} />}
        <input ref={uploadRef} type="file" multiple hidden onChange={uploadFiles} />
      </div>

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

  return (
    <section ref={finderRef} className={`project-finder${inProject ? ' project-finder--in-project' : ''}`} aria-label={`${projectName} workspace`} data-inspecting={inspecting || undefined}>
      {inProject && explorerNode && createPortal(<div className="project-finder-side">{explorer}</div>, explorerNode)}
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
              <header className="project-finder__pane-head">
                <button type="button" className="project-icon-button project-finder__pane-back" aria-label="Back to files" onClick={closeFileView}><ArrowLeft size={18} /></button>
                <div className="project-finder__pane-title">
                  <strong>{selectedName}</strong>
                  {selected !== selectedName && <small>{selected}</small>}
                </div>
                {gitDiff?.available && gitDiff.status !== 'clean' && <ChangeLineCounts {...countedLines({ available: true, additions: gitDiff.additions, deletions: gitDiff.deletions })} />}
                <div className="project-finder__pane-actions">
                  {['image', 'pdf', 'binary'].includes(fileKind) && (
                    <button type="button" onClick={() => downloadFile()}>Download</button>
                  )}
                  {!readOnly && fileKind === 'text' && !windowed && !editing && (
                    <button type="button" onClick={() => { setEditing(true); selectView('code') }}><Pencil size={14} aria-hidden="true" /> Edit</button>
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
                      <span className="project-source-editor__state" role="status">{saveStatus({ saving, refused: Boolean(shownNotSaved), typing: dirty || unconfirmed })}</span>
                      <button type="button" disabled={saving} onClick={() => void saveFile({ finish: true })}>Done</button>
                    </>
                  )}
                </div>
              </header>
              {(viewCount > 1 || fileView === 'changes') && <div className="project-finder__view-switch" role="group" aria-label="File view">
                {previewable && <button type="button" aria-pressed={fileView === 'preview'} onClick={() => selectView('preview')}>Preview</button>}
                {fileKind === 'text' && <button type="button" aria-pressed={fileView === 'code'} onClick={() => selectView('code')}>Code{dirty || unconfirmed ? ' •' : ''}</button>}
                {gitStatus?.available && <button type="button" aria-pressed={fileView === 'changes'} onClick={() => selectView('changes')}>Changes</button>}
                {fileView === 'changes' && (
                  <div className="project-finder__diff-layout" role="group" aria-label="Diff layout">
                    <button type="button" aria-pressed={diffLayout === 'split'} onClick={() => setDiffLayout('split')}><Columns2 size={13} aria-hidden="true" /> Side by side</button>
                    <button type="button" aria-pressed={diffLayout === 'unified'} onClick={() => setDiffLayout('unified')}><Rows2 size={13} aria-hidden="true" /> Inline</button>
                  </div>
                )}
              </div>}
              {fileError && <p className="projects-error" role="alert">{fileError}</p>}
              {shownNotSaved && (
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
              {remoteChange && (
                <div className="project-finder__conflict" role="alert">
                  <div>
                    <strong>{remoteChange.deleted ? 'This file was removed elsewhere' : remoteChange.replaced ? 'Another file may have this name now' : remoteChange.unsure ? 'Your last save may not have arrived' : 'This file changed elsewhere'}</strong>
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
                    {remoteChange.unsure && !remoteChange.replaced && (
                      <button type="button" disabled={busy || saving} onClick={saveMine}>Save mine</button>
                    )}
                    <button type="button" disabled={busy || saving} onClick={() => void saveConflictCopy()}>
                      Keep as a new file
                    </button>
                    <button
                      type="button"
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
                    </button>
                  </div>
                </div>
              )}
              <div className="project-finder__surface">
                {fileView === 'changes' ? <ProjectFileDiff query={gitDiffQuery} changed={checkSelectedGitChange && gitDiff?.status !== 'clean'} dirty={dirty} layout={diffLayout} /> : fileLoading && fileKind === 'none' ? (
                  <div className="project-document__empty" role="status"><p>Opening file…</p></div>
                ) : fileKind === 'text' ? (
                  csvLike && fileView === 'preview' && !windowed ? (
                    <div className="project-sheet" data-editing={editing || undefined}>
                      {editing && <div className="project-sheet__toolbar" role="toolbar" aria-label="Spreadsheet actions">
                        <button type="button" onClick={appendCsvRow}><Plus size={14} aria-hidden="true" /> Row</button>
                        <button type="button" onClick={appendCsvColumn}><Plus size={14} aria-hidden="true" /> Column</button>
                        <span>{csvRows.length > 1 ? `${csvRows.length - 1} rows` : 'No data rows'}</span>
                      </div>}
                      <div className="project-sheet__scroll">
                        <table aria-label={`${selectedName} spreadsheet`}>
                          <thead><tr>{(csvRows[0] || ['']).map((cell, columnIndex) => <th key={columnIndex}>{editing ? <input aria-label={`Column ${columnIndex + 1} heading`} value={cell} onChange={event => updateCsv(0, columnIndex, event.target.value)} /> : cell || `Column ${columnIndex + 1}`}</th>)}</tr></thead>
                          <tbody>{csvRows.slice(1).map((row, rowOffset) => <tr key={rowOffset}>{row.map((cell, columnIndex) => <td key={columnIndex}>{editing ? <input aria-label={`Row ${rowOffset + 1}, column ${columnIndex + 1}`} value={cell} onChange={event => updateCsv(rowOffset + 1, columnIndex, event.target.value)} /> : cell}</td>)}</tr>)}</tbody>
                        </table>
                      </div>
                    </div>
                  ) : markdownLike && fileView === 'preview' && editing && !windowed ? (
                    <div className="project-finder__live-edit">
                      <section className="project-finder__live-code" aria-label="Markdown editor">
                        <span>Markdown</span>
                        <CodeEditor key={selected} ext={extensionOf(selected)} narrow={narrow} label={`Edit ${selected}`} value={content} spellCheck onChange={editorChanged} onSave={() => void saveFile()} live={liveDocument} />
                      </section>
                      <section className="project-finder__live-preview" aria-label="Live reading preview">
                        <span>Reading view</span>
                        <article className="project-markdown" dangerouslySetInnerHTML={{ __html: markdownPreview }} />
                      </section>
                    </div>
                  ) : markdownLike && fileView === 'preview' ? (
                    <div className="project-markdown__scroll"><article className="project-markdown" dangerouslySetInnerHTML={{ __html: markdownPreview }} /></div>
                  ) : htmlLike && fileView === 'preview' && editing && !windowed ? (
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
                  ) : editing && !windowed ? (
                    <CodeEditor key={selected} ext={extensionOf(selected)} narrow={narrow} label={`Edit ${selected}`} value={content} onChange={editorChanged} onSave={() => void saveFile()} live={liveDocument} />
                  ) : (
                    <div className="project-finder__code">
                      <p className="project-source-editor__scroll-hint">Scroll sideways to see long lines</p>
                      {windowed && (
                        <p className="project-finder__notice" role="status">
                          Large file — showing lines 1–{codeWindow.shownLines.toLocaleString()} of {codeWindow.totalLines.toLocaleString()}. Download to see all of it.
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
                  <ProjectPdfPreview data={pdfData} title={selected} />
                ) : fileKind === 'binary' ? (
                  <div className="project-document__empty"><File size={42} strokeWidth={1.4} /><h2>Preview unavailable</h2><p>This file is preserved as-is and can be downloaded.</p><button type="button" onClick={() => downloadFile()}>Download</button></div>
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
  usePopoverDismiss(open, rootRef, useCallback(() => setOpen(false), []))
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
        <div className="project-finder__add-menu" role="menu" aria-label="Add to Files">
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
