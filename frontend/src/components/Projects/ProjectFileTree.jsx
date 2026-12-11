/* The Finder's file tree: folders expand in place and load on first open; each row carries the file actions menu
   (its ⋯ button, a right-click, or on a touch screen a long press). */
import { useCallback, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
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
import { jsonOrThrow } from '../../api/client.js'
import { artifactTypeForFile } from '../../lib/projectArtifacts.js'
import { filterEntries } from '../../lib/projectFinderNav.js'
import { gitAnnotationForEntry } from '../../lib/projectGit.js'
import usePopoverDismiss from './usePopoverDismiss.js'

export const CODE_EXTS = new Set([
  'html', 'htm', 'css', 'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'json', 'py',
  'sh', 'bash', 'yml', 'yaml', 'toml', 'sql', 'rs', 'go', 'java', 'c', 'cpp',
  'h', 'xml', 'svg',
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
// keeps every folder visible (and open) so matches deeper down stay reachable.
function visibleRows(entries, filter) {
  const byName = (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' })
  const dirs = entries.filter(entry => entry.type === 'directory').sort(byName)
  const files = entries.filter(entry => entry.type !== 'directory')
  return [...dirs, ...(filter ? filterEntries(files, filter) : files.sort(byName))]
}

// `tree` is one bundle of state and actions from the Finder:
// { source, filter, expanded, toggle, selected, unsaved (Set of paths),
//   readOnly, busy, gitChanges, artifactTypes, excludedBuilders, onOpen(path),
//   onRename(entry, name), onMove(entry, folder), onDownload(path),
//   onDelete(path), onBuildAs(path, type) | null }
export default function ProjectFileTree({ tree, rootQuery }) {
  const entries = rootQuery.data?.entries || []
  if (rootQuery.isLoading) return <p className="projects-empty" role="status">Loading files…</p>
  if (rootQuery.isError) return <div className="projects-empty" role="alert"><p>Files are unavailable.</p><button type="button" onClick={() => rootQuery.refetch()}>Try again</button></div>
  if (entries.length === 0) return <p className="projects-empty">This project has no files yet.</p>
  const rows = visibleRows(entries, tree.filter)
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
  const open = entry.type === 'directory' && (tree.expanded.has(entry.path) || !!tree.filter)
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
  const rows = visibleRows(query.data?.entries || [], tree.filter)
  if (rows.length === 0) return <p className="project-tree__note" style={indent}>{tree.filter ? 'No matches' : 'Empty folder'}</p>
  return rows.map(entry => <TreeEntry key={entry.path} entry={entry} depth={depth} tree={tree} />)
}

const MENU_WIDTH = 220
const MENU_HEIGHT = 230

function TreeRow({ entry, depth, open, tree }) {
  const [menu, setMenu] = useState(null) // { left, top } while open
  const [mode, setMode] = useState(null) // 'rename' | 'move' | null
  const [value, setValue] = useState('')
  const menuRef = useRef(null)
  const isDir = entry.type === 'directory'
  const active = !isDir && entry.path === tree.selected
  const annotation = gitAnnotationForEntry(tree.gitChanges, entry)
  const artifactType = !isDir && tree.onBuildAs ? artifactTypeForFile(entry.name, tree.artifactTypes, tree.excludedBuilders) : null
  const hasMenu = !tree.readOnly || !isDir

  usePopoverDismiss(!!menu, menuRef, useCallback(() => setMenu(null), []))

  // A long press opens the menu on touch screens, where the ⋯ button stays
  // hidden; iOS never sends the contextmenu event that does it on Android.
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
    const ok = mode === 'rename' ? await tree.onRename(entry, trimmed) : await tree.onMove(entry, trimmed)
    if (ok !== false) setMode(null)
  }
  const indent = { '--tree-depth': depth }

  if (!tree.readOnly && mode) {
    return (
      <form className="project-tree__form" style={indent} onSubmit={submit} onKeyDown={event => { if (event.key === 'Escape') setMode(null) }}>
        <label htmlFor={`tree-${mode}-${entry.path}`}>{mode === 'rename' ? 'Rename to' : 'Move to folder'}</label>
        <input id={`tree-${mode}-${entry.path}`} autoFocus value={value} maxLength={2048} placeholder={mode === 'move' ? 'destination/folder' : entry.name} onChange={event => setValue(event.target.value)} />
        <button type="submit" disabled={tree.busy}>Save</button>
        <button type="button" onClick={() => setMode(null)}>Cancel</button>
      </form>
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
        <div ref={menuRef} className="project-tree__menu" role="menu" style={menu}>
          {!tree.readOnly && <button type="button" role="menuitem" onClick={() => begin('rename')}><Pencil size={14} /> Rename</button>}
          {!tree.readOnly && <button type="button" role="menuitem" onClick={() => begin('move')}><FolderInput size={14} /> Move…</button>}
          {!isDir && <button type="button" role="menuitem" onClick={() => { setMenu(null); tree.onDownload(entry.path) }}><Download size={14} /> Download</button>}
          {artifactType && <button type="button" role="menuitem" onClick={() => { setMenu(null); tree.onBuildAs(entry.path, artifactType) }}><Hammer size={14} /> Build as {artifactType.name}</button>}
          {!tree.readOnly && <button type="button" role="menuitem" className="project-menu__danger" onClick={() => { setMenu(null); tree.onDelete(entry.path) }}><Trash2 size={14} /> Delete</button>}
        </div>,
        document.body,
      )}
    </div>
  )
}
