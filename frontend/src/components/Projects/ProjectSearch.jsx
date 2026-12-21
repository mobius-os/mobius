/* The project's finder (Ctrl+P): file names first, then lines of text inside
   files. The server searches every file the project shares and answers a page
   at a time (backend project_search.py); "Show more results" asks for the
   next page, so no match is ever out of reach. */
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery } from '@tanstack/react-query'
import { jsonOrThrow } from '../../api/client.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import { entryIcon } from './ProjectFileTree.jsx'
import './ProjectSearch.css'

// Rows asked for at a time. A page the server cut short to answer promptly
// continues by itself, so each step shows this many rows unless the search
// has reached the end.
const PAGE_ROWS = 100
// Names listed from the file index while nothing is typed, or while the search
// for what is typed is still on its way.
const INDEX_ROWS = 50

// Every file in the project (one recursive listing, bounded by the server):
// { files, truncated }. The tree's filter and the finder share it.
export function useProjectFileIndex(source, enabled) {
  return useQuery({
    queryKey: source ? [...source.filesKey(''), 'recursive'] : ['projects', 'files', 'none'],
    queryFn: async ({ signal }) => {
      const data = await jsonOrThrow(await source.files('', { signal, recursive: true }), 'Files failed:')
      return { files: (data?.entries || []).filter(entry => entry.type !== 'directory'), truncated: !!data?.truncated }
    },
    enabled,
    staleTime: 5_000,
  })
}

// The folder a file is in ('' at the top level), so hits in files of the same
// name in different folders read apart.
function folderOf(path) {
  return path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''
}

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function Highlighted({ text, needle }) {
  if (!needle) return text
  const parts = String(text).split(new RegExp(`(${escapeRegExp(needle)})`, 'ig'))
  return parts.map((part, index) => (part.toLowerCase() === needle.toLowerCase() ? <mark key={index}>{part}</mark> : part))
}

const IDLE = { status: 'idle', query: '', source: null, names: [], lines: [], next: null, more: false, error: '' }

function searchError(cause) {
  return `Couldn’t search inside files. ${cause?.message || ''}`.trim()
}

// Pages from `cursor` on until PAGE_ROWS rows are in hand or nothing is left.
async function collect(source, needle, cursor, signal) {
  const names = []
  const lines = []
  let next = cursor
  do {
    const page = await jsonOrThrow(await source.search(needle, next, { signal }), 'Search failed:')
    names.push(...(page?.names || []))
    lines.push(...(page?.lines || []))
    next = page?.next || null
  } while (next && names.length + lines.length < PAGE_ROWS)
  return { names, lines, next }
}

// Searches the project for `query`. Each state names the query and source it
// was computed for (`query`, `source`), so a reader can tell a finished search
// for what is typed now from one still standing for an earlier query.
// `showMore` adds the next rows; `next` is null once every file was searched.
export function useProjectSearch(source, query, enabled = true) {
  const [state, setState] = useState(IDLE)
  const controllerRef = useRef(null)
  const needle = query.trim()

  useEffect(() => {
    if (!enabled || !needle || !source) { setState(IDLE); return undefined }
    const controller = new AbortController()
    controllerRef.current = controller
    setState({ ...IDLE, status: 'searching', query: needle, source })
    const timer = window.setTimeout(async () => {
      try {
        const found = await collect(source, needle, null, controller.signal)
        if (!controller.signal.aborted) setState({ ...IDLE, ...found, status: 'done', query: needle, source })
      } catch (cause) {
        if (cause?.name === 'AbortError' || controller.signal.aborted) return
        setState({ ...IDLE, status: 'error', query: needle, source, error: searchError(cause) })
      }
    }, 250)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [enabled, needle, source])

  const showMore = useCallback(async () => {
    const controller = controllerRef.current
    if (state.status !== 'done' || !state.next || state.more || !controller) return
    const { query: asked, source: from, next } = state
    const current = value => value.query === asked && value.source === from && !controller.signal.aborted
    setState(value => (current(value) ? { ...value, more: true, error: '' } : value))
    try {
      const found = await collect(from, asked, next, controller.signal)
      setState(value => (current(value)
        ? { ...value, names: [...value.names, ...found.names], lines: [...value.lines, ...found.lines], next: found.next, more: false }
        : value))
    } catch (cause) {
      if (cause?.name === 'AbortError') return
      setState(value => (current(value) ? { ...value, more: false, error: searchError(cause) } : value))
    }
  }, [state])

  return { ...state, showMore }
}

// The search to show for `needle` in `source`: the one that was run for exactly
// that query in that source, once it has answered. While a newer search is
// pending, an earlier query's results are not shown and cannot be opened.
// null until the search for `needle` has answered.
export function searchFor(search, needle, source) {
  if (!needle) return null
  return search?.status === 'done' && search.query === needle && search.source === source ? search : null
}

function fileRow(path, name) {
  return { key: path, entry: { name, path, type: 'file' }, path, line: null }
}

// The finder's rows for `needle`: file names that match, best first, then the
// lines of text inside files. Until the search for `needle` has answered
// (`found` null), names come from the file index.
export function quickOpenRows(files, needle, found) {
  if (found) {
    return [
      ...found.names.map(row => fileRow(row.path, row.name)),
      ...found.lines.map(hit => ({ ...fileRow(hit.path, hit.name), key: `${hit.path}:${hit.line}`, line: hit.line, text: hit.text.trim() })),
    ]
  }
  const lower = needle.toLowerCase()
  const named = lower
    ? (files || []).filter(entry => entry.path.toLowerCase().includes(lower))
      .sort((a, b) => Number(!a.name.toLowerCase().startsWith(lower)) - Number(!b.name.toLowerCase().startsWith(lower)) || a.path.length - b.path.length)
    : files || []
  return named.slice(0, INDEX_ROWS).map(entry => ({ ...fileRow(entry.path, entry.name), entry }))
}

// The finder (Ctrl+P): type part of a file name or some text; arrows move,
// Enter opens the file as one of the project's tabs.
export function ProjectQuickOpen({ source, onOpen, onClose }) {
  // Window-scoped by design (PaneHost.jsx): the finder is a full-viewport
  // modal like the project's other windows; its host resolves to the body.
  const windowHost = useOverlayHost('window').host
  const [query, setQuery] = useState('')
  const [cursor, setCursor] = useState(0)
  const index = useProjectFileIndex(source, true)
  const search = useProjectSearch(source, query)
  const inputRef = useRef(null)
  const needle = query.trim()
  // Only results found for what is typed now: Enter never opens a line found
  // for an earlier query while the search for this one is still running.
  const found = searchFor(search, needle, source)
  const matches = useMemo(() => quickOpenRows(index.data?.files, needle, found), [index.data, needle, found])
  const searching = !!needle && !found && search.status !== 'error'
  const failed = needle && search.status === 'error' && search.query === needle ? search.error : ''
  const firstLine = matches.findIndex(row => row.line != null)
  const open = row => { onOpen(row.path, true, row.line); onClose() }
  useEffect(() => { inputRef.current?.focus() }, [])
  useEffect(() => { setCursor(0) }, [query])
  return createPortal(
    <div className="project-quick-open" role="presentation" onPointerDown={event => { if (event.target === event.currentTarget) onClose() }}>
      <div className="project-quick-open__box" role="dialog" aria-label="Search this project">
        <input
          ref={inputRef}
          value={query}
          placeholder="Search file names and text"
          aria-label="Search file names and text"
          onChange={event => setQuery(event.target.value)}
          onKeyDown={event => {
            if (event.key === 'Escape') { event.preventDefault(); onClose() }
            else if (event.key === 'ArrowDown') { event.preventDefault(); setCursor(current => Math.min(current + 1, Math.max(0, matches.length - 1))) }
            else if (event.key === 'ArrowUp') { event.preventDefault(); setCursor(current => Math.max(current - 1, 0)) }
            else if (event.key === 'Enter' && matches[cursor]) { event.preventDefault(); open(matches[cursor]) }
          }}
        />
        <div className="project-quick-open__list" role="listbox" aria-label="Matching files and text">
          {index.isLoading && !needle ? <p className="project-quick-open__hint" role="status">Loading files…</p> : matches.length === 0 && found && !found.next ? <p className="project-quick-open__hint">No matches</p> : matches.map((row, position) => (
            <Fragment key={row.key}>
              {position === firstLine && <p className="project-quick-open__heading">In files</p>}
              <button type="button" role="option" aria-selected={position === cursor} className={`${position === cursor ? 'is-active' : ''}${row.line != null ? ' project-quick-open__hit' : ''}`} onMouseEnter={() => setCursor(position)} onClick={() => open(row)} title={row.path}>
                <span aria-hidden="true">{entryIcon(row.entry, 14)}</span>
                {row.line != null
                  ? <><span>{row.entry.name}</span><code><Highlighted text={row.text} needle={needle} /></code><small>{folderOf(row.path) ? `${folderOf(row.path)} · ` : ''}{row.line}</small></>
                  : <><span>{row.entry.name}</span><small>{folderOf(row.path)}</small></>}
              </button>
            </Fragment>
          ))}
          {searching && <p className="project-quick-open__hint" role="status">Searching inside files…</p>}
          {found?.next && (
            <button type="button" className="project-quick-open__more" disabled={found.more} onClick={found.showMore}>
              {found.more ? 'Searching inside files…' : 'Show more results'}
            </button>
          )}
          {(failed || found?.error) && <p className="project-quick-open__hint" role="alert">{failed || found.error}</p>}
        </div>
      </div>
    </div>,
    windowHost,
  )
}
