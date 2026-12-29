/* The Finder's file tree: folders expand in place and load on first open; each row carries the file actions menu
   (its ⋯ button, a right-click, or on a touch screen a long press), and Move… picks from the project's folders. */
import { useCallback, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import Download from 'lucide-react/dist/esm/icons/download.mjs'
import Ellipsis from 'lucide-react/dist/esm/icons/ellipsis.mjs'
import File from 'lucide-react/dist/esm/icons/file.mjs'
import FileCode from 'lucide-react/dist/esm/icons/file-code.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import Folder from 'lucide-react/dist/esm/icons/folder.mjs'
import FolderInput from 'lucide-react/dist/esm/icons/folder-input.mjs'
import FolderOpen from 'lucide-react/dist/esm/icons/folder-open.mjs'
import Hammer from 'lucide-react/dist/esm/icons/hammer.mjs'
import Image from 'lucide-react/dist/esm/icons/image.mjs'
import Pencil from 'lucide-react/dist/esm/icons/pencil.mjs'
import Trash2 from 'lucide-react/dist/esm/icons/trash-2.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import { jsonOrThrow } from '../../api/client.js'
import { artifactTypeForFile } from '../../lib/projectArtifacts.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { filterEntries, foldersOfFiles, moveChoices, parentPath, typedFolder } from '../../lib/projectFinderNav.js'
import { gitAnnotationForEntry } from '../../lib/projectGit.js'
import Button from '../ui/Button.jsx'
import { useProjectFileIndex } from './ProjectSearch.jsx'
import useMenuKeys from './useMenuKeys.js'
import usePopoverDismiss from './usePopoverDismiss.js'

export const CODE_EXTS = new Set([
  'html', 'htm', 'css', 'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'json', 'py',
  'sh', 'bash', 'yml', 'yaml', 'toml', 'sql', 'rs', 'go', 'java', 'c', 'cpp',
  'h', 'xml', 'svg', 'jsonl', 'ndjson', 'ipynb', 'gitignore',
])

export function extensionOf(path) {
  return String(path ?? '').split('.').pop()?.toLowerCase() || ''
}

export function entryIcon(entry, size, open = false) {
  if (entry.type === 'directory') return open ? <FolderOpen size={size} /> : <Folder size={size} />
  const ext = extensionOf(entry.name)
  if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'avif'].includes(ext)) return <Image size={size} />
  if (CODE_EXTS.has(ext)) return <FileCode size={size} />
  if (['md', 'txt', 'tex', 'csv', 'pdf'].includes(ext)) return <FileText size={size} />
  return <File size={size} />
}

export function formatSize(bytes) {
  if (!Number.isFinite(bytes)) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.ceil(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

// Folders list directories first, then files, each alphabetical. A filter
// keeps only the folders with a match somewhere inside (`filterFolders`, from
// the project's file index) and opens them; until that index is known
// (`undefined`) folders stay as they are, and when it cannot tell (`null`: a
// listing too large to index) every folder stays visible and open.
function visibleRows(entries, filter, filterFolders) {
  const byName = (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' })
  let dirs = entries.filter(entry => entry.type === 'directory').sort(byName)
  if (filter && filterFolders) dirs = dirs.filter(entry => filterFolders.has(entry.path))
  const files = entries.filter(entry => entry.type !== 'directory')
  return [...dirs, ...(filter ? filterEntries(files, filter) : files.sort(byName))]
}

function openByFilter(tree, path) {
  if (!tree.filter || tree.filterFolders === undefined) return false
  return tree.filterFolders === null || tree.filterFolders.has(path)
}

// `tree` is one bundle of state and actions from the Finder:
// { source, filter, expanded, toggle, selected, unsaved (Set of paths),
//   filterFolders (Set | null | undefined, see visibleRows),
//   readOnly, busy, gitChanges, artifactTypes, excludedBuilders, onOpen(path),
//   onRename(entry, name), onMove(entry, folder, { createFolders,
//   expectSource }) → true | false | { folderMissing, source } (see
//   moveEntry), onDownload(path),
//   onDelete(path), onBuildAs(path, type) | null }
export default function ProjectFileTree({ tree, rootQuery }) {
  const entries = rootQuery.data?.entries || []
  if (rootQuery.isLoading) return <p className="projects-empty" role="status">Loading files…</p>
  if (rootQuery.isError) return <div className="projects-empty" role="alert"><p>Files are unavailable.</p><Button variant="outline" onClick={() => rootQuery.refetch()}>Try again</Button></div>
  if (entries.length === 0) return <p className="projects-empty">This project has no files yet.</p>
  const rows = visibleRows(entries, tree.filter, tree.filterFolders)
  if (rows.length === 0) return <p className="projects-empty" role="status">Nothing matches “{tree.filter}”.</p>
  return (
    // A list of buttons, not an ARIA tree: Tab, Enter and Space move and act,
    // and a folder's button says whether it is open.
    <div className="project-tree" role="group" aria-label="Project files">
      {rows.map(entry => <TreeEntry key={entry.path} entry={entry} depth={0} tree={tree} />)}
    </div>
  )
}

function TreeEntry({ entry, depth, tree }) {
  const open = entry.type === 'directory' && (tree.expanded.has(entry.path) || openByFilter(tree, entry.path))
  return (
    <>
      <TreeRow entry={entry} depth={depth} open={open} tree={tree} />
      {open && <TreeFolder path={entry.path} depth={depth + 1} tree={tree} />}
    </>
  )
}

function TreeFolder({ path, depth, tree }) {
  const query = useQuery({
    queryKey: tree.source.filesKey(path),
    queryFn: async ({ signal }) => jsonOrThrow(await tree.source.files(path, { signal }), 'Files failed:'),
    placeholderData: keepPreviousData,
  })
  const indent = { '--tree-depth': depth }
  if (query.isLoading) return <p className="project-tree__note" style={indent} role="status">Loading…</p>
  if (query.isError) return <p className="project-tree__note" style={indent} role="alert">Folder unavailable. <button type="button" onClick={() => query.refetch()}>Try again</button></p>
  const rows = visibleRows(query.data?.entries || [], tree.filter, tree.filterFolders)
  if (rows.length === 0) {
    // A filtered folder with nothing to show just ends, rather than saying so.
    if (tree.filter && tree.filterFolders !== null) return null
    return <p className="project-tree__note" style={indent}>{tree.filter ? 'No matches' : 'Empty folder'}</p>
  }
  return rows.map(entry => <TreeEntry key={entry.path} entry={entry} depth={depth} tree={tree} />)
}

const MENU_WIDTH = 220
const MENU_HEIGHT = 230

function TreeRow({ entry, depth, open, tree }) {
  const [menu, setMenu] = useState(null) // { left, top } while open
  const [mode, setMode] = useState(null) // 'rename' | 'move' | null
  const [value, setValue] = useState('')
  // Window-scoped by design (PaneHost.jsx): the row action menu is placed by
  // on-screen coordinates and may extend past the pane. Resolves to the body.
  const windowHost = useOverlayHost('window').host
  const isDir = entry.type === 'directory'
  const active = !isDir && entry.path === tree.selected
  const annotation = gitAnnotationForEntry(tree.gitChanges, entry)
  const artifactType = !isDir && tree.onBuildAs ? artifactTypeForFile(entry.name, tree.artifactTypes, tree.excludedBuilders) : null
  const hasMenu = !tree.readOnly || !isDir

  const closeMenu = useCallback(() => setMenu(null), [])
  const { menuRef, onKeyDown } = useMenuKeys(!!menu, closeMenu)
  usePopoverDismiss(!!menu, menuRef, closeMenu)

  // On a touch screen a long press opens the menu too, beside the ⋯ button;
  // iOS never sends the contextmenu event that does it on Android.
  // The tap that ends a long press is swallowed so it does not open the file.
  const pressRef = useRef(null)
  const pressedRef = useRef(false)
  function cancelPress() { clearTimeout(pressRef.current?.timer); pressRef.current = null }
  const longPress = hasMenu ? {
    onPointerDown: event => {
      pressedRef.current = false
      if (event.pointerType !== 'touch') return
      const { clientX: x, clientY: y } = event
      pressRef.current = { x, y, timer: setTimeout(() => { pressRef.current = null; pressedRef.current = true; openMenuAt(x, y) }, 500) }
    },
    onPointerMove: event => {
      const press = pressRef.current
      if (press && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 10) cancelPress()
    },
    onPointerUp: cancelPress,
    onPointerCancel: cancelPress,
  } : {}

  function openMenuAt(x, y) {
    setMenu({
      left: Math.max(8, Math.min(x, window.innerWidth - MENU_WIDTH - 8)),
      top: Math.max(8, Math.min(y, window.innerHeight - MENU_HEIGHT - 8)),
    })
  }
  function begin(next) {
    setMenu(null)
    setMode(next)
    setValue(next === 'rename' ? entry.name : '')
  }
  async function submit(event) {
    event.preventDefault()
    const trimmed = value.trim()
    if (!trimmed) { setMode(null); return }
    const ok = await tree.onRename(entry, trimmed)
    if (ok !== false) setMode(null)
  }
  const indent = { '--tree-depth': depth }

  if (!tree.readOnly && mode === 'move') return <ProjectMoveRow entry={entry} depth={depth} tree={tree} onDone={() => setMode(null)} />
  if (!tree.readOnly && mode) {
    return (
      <ProjectNameRow
        depth={depth}
        icon={entryIcon(entry, 15)}
        label={`Rename ${entry.name}`}
        value={value}
        placeholder={entry.name}
        busy={tree.busy}
        selectStem
        onChange={setValue}
        onSubmit={submit}
        onCancel={() => setMode(null)}
      />
    )
  }

  return (
    <div
      className={`project-tree__row${active ? ' project-tree__row--active' : ''}`}
      style={indent}
      onContextMenu={hasMenu ? event => { event.preventDefault(); openMenuAt(event.clientX, event.clientY) } : undefined}
      {...longPress}
    >
      <button
        type="button"
        className="project-tree__main"
        disabled={tree.busy}
        title={entry.path}
        aria-current={active ? 'true' : undefined}
        aria-expanded={isDir ? open : undefined}
        onClick={() => {
          if (pressedRef.current) { pressedRef.current = false; return }
          if (isDir) tree.toggle(entry.path)
          else tree.onOpen(entry.path)
        }}
      >
        <span className={`project-tree__chevron${open ? ' project-tree__chevron--open' : ''}`} aria-hidden="true">{isDir && <ChevronRight size={13} />}</span>
        <span className="project-tree__icon" aria-hidden="true">{entryIcon(entry, 15, open)}</span>
        <span className={`project-tree__name${annotation?.status ? ` project-tree__name--${annotation.status}` : ''}`}>{entry.name}</span>
        {!isDir && Number.isFinite(entry.size) && <small className="project-tree__size">{formatSize(entry.size)}</small>}
        {!isDir && tree.unsaved?.has(entry.path) && <span className="project-tree__unsaved" title="Unsaved changes" aria-label="Unsaved changes" />}
        {annotation && <span className={`project-finder__git-badge project-finder__git-badge--${annotation.status || annotation.kind}`} title={annotation.label} aria-label={annotation.label}>{annotation.code}</span>}
      </button>
      {hasMenu && (
        <button
          type="button"
          className="project-tree__menu-button"
          aria-label={`Actions for ${entry.name}`}
          aria-haspopup="menu"
          aria-expanded={!!menu}
          disabled={tree.busy}
          onClick={event => {
            if (menu) { setMenu(null); return }
            const rect = event.currentTarget.getBoundingClientRect()
            openMenuAt(rect.left, rect.bottom + 4)
          }}
        ><Ellipsis size={15} /></button>
      )}
      {menu && createPortal(
        <div ref={menuRef} className="project-tree__menu" role="menu" aria-label={`Actions for ${entry.name}`} style={menu} onKeyDown={onKeyDown}>
          {!tree.readOnly && <button type="button" role="menuitem" onClick={() => begin('move')}><FolderInput size={16} /> Move…</button>}
          {!tree.readOnly && <button type="button" role="menuitem" onClick={() => begin('rename')}><Pencil size={16} /> Rename</button>}
          {!isDir && <button type="button" role="menuitem" onClick={() => { setMenu(null); tree.onDownload(entry.path) }}><Download size={16} /> Download</button>}
          {artifactType && <button type="button" role="menuitem" onClick={() => { setMenu(null); tree.onBuildAs(entry.path, artifactType) }}><Hammer size={16} /> Build as {artifactType.name}</button>}
          {!tree.readOnly && <button type="button" role="menuitem" className="project-menu__danger" onClick={() => { setMenu(null); tree.onDelete(entry.path, entry) }}><Trash2 size={16} /> Delete</button>}
        </div>,
        windowHost,
      )}
    </div>
  )
}


/* Move…: the folders the item can go to, narrowed by what is typed, one tap
   each, or Enter for the typed folder. The list only suggests: it can be
   partial, loading, or older than a rename. The server decides whether the
   folder is there, at the moment of the move, and one that is not is made only
   after the person confirms, so a typo or a stale suggestion never makes a
   folder without a word. */
export function ProjectMoveRow({ entry, depth, tree, onDone }) {
  const [value, setValue] = useState('')
  const index = useProjectFileIndex(tree.source, true)
  const folders = useMemo(() => foldersOfFiles(index.data?.files), [index.data])
  const choiceIndent = { '--tree-depth': depth + 1 }

  // `confirmed` is the server's name for the item it was asked to move: the
  // confirmation moves that item, or nothing if another took its place.
  async function moveTo(folder, confirmed = null) {
    const outcome = await tree.onMove(entry, folder, confirmed
      ? { createFolders: true, expectSource: confirmed.source }
      : { createFolders: false })
    if (outcome?.folderMissing && !confirmed) {
      void index.refetch()
      const create = await confirmDialog({
        title: 'Create a new folder?',
        message: `There is no folder “${folder}” in this project now. Moving “${entry.name}” there creates it.`,
        confirmLabel: 'Create and move',
      })
      if (create) await moveTo(folder, outcome)
      return
    }
    if (outcome !== false) onDone()
  }
  async function submit(event) {
    event.preventDefault()
    if (tree.busy || !value.trim()) return
    const folder = typedFolder(value)
    if (folder === parentPath(entry.path)) { onDone(); return }
    await moveTo(folder)
  }

  return (
    <>
      <ProjectNameRow
        depth={depth}
        icon={<FolderInput size={15} />}
        label={`Move ${entry.name} to folder`}
        value={value}
        placeholder="Find a folder"
        busy={tree.busy}
        prefix={`${entry.name} to`}
        onChange={setValue}
        onSubmit={submit}
        onCancel={onDone}
      />
      {/* Escape cancels from a folder button too, as from the field. */}
      <div role="group" aria-label={`Folders to move ${entry.name} to`} onKeyDown={event => { if (event.key === 'Escape' && !tree.busy) { event.stopPropagation(); onDone() } }}>
        {index.isLoading && <p className="project-tree__note" style={choiceIndent} role="status">Finding folders…</p>}
        {index.isError && <p className="project-tree__note" style={choiceIndent} role="status">Folders could not be listed; type a folder’s full path.</p>}
        {index.data?.truncated && <p className="project-tree__note" style={choiceIndent} role="status">Not every folder is listed; type a folder’s full path.</p>}
        {moveChoices(folders, entry, value).map(folder => (
          <div key={folder || '/'} className="project-tree__row" style={choiceIndent}>
            {/* The full path wraps, so two long ones read apart before a tap moves the item. */}
            <button type="button" className="project-tree__main project-tree__main--path" disabled={tree.busy} onClick={() => void moveTo(folder)}>
              <span className="project-tree__chevron" aria-hidden="true" />
              <span className="project-tree__icon" aria-hidden="true"><Folder size={15} /></span>
              <span className="project-tree__name">{folder || 'Top level'}</span>
            </button>
          </div>
        ))}
      </div>
    </>
  )
}

/* Naming a file or folder in place (new file, new folder, rename, move): a
   row shaped like the tree's own rows, so editing a name looks like the row it
   becomes. Enter saves, Escape cancels. */
export function ProjectNameRow({ depth = 0, icon, label, value, placeholder, busy, prefix = null, selectStem, onChange, onSubmit, onCancel }) {
  return (
    <form
      className="project-name-row"
      title={label}
      style={{ '--tree-depth': depth }}
      onSubmit={onSubmit}
      onKeyDown={event => { if (event.key === 'Escape' && !busy) { event.stopPropagation(); onCancel() } }}
    >
      <span className="project-tree__icon" aria-hidden="true">{icon}</span>
      {/* What is being named or moved, when the field itself does not say. */}
      {prefix && <span className="project-name-row__prefix" aria-hidden="true">{prefix}</span>}
      <input
        className="project-name-row__input"
        aria-label={label}
        autoFocus
        value={value}
        maxLength={2048}
        placeholder={placeholder}
        spellCheck={false}
        autoComplete="off"
        enterKeyHint="done"
        readOnly={busy}
        onFocus={selectStem ? event => {
          const dot = event.target.value.lastIndexOf('.')
          event.target.setSelectionRange(0, dot > 0 ? dot : event.target.value.length)
        } : undefined}
        onChange={event => onChange(event.target.value)}
      />
      <button type="button" className="project-name-row__cancel" aria-label="Cancel" title="Cancel (Esc)" disabled={busy} onClick={onCancel}><X size={14} aria-hidden="true" /></button>
    </form>
  )
}
