/* The project's finder (Ctrl+P): file names first, then lines of text inside
   files. The server searches every file the project shares and answers a page
   at a time (backend project_search.py); each page shows as it arrives and
   "Show more results" asks for the next, so no match is ever out of reach.
   A project on an older Möbius says it has no such search; its text files are
   then read from here, within bounds (lib/projectTextScan.js). */
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { createPortal } from 'react-dom'
import { notifyManager, useQuery, useQueryClient } from '@tanstack/react-query'
import { jsonOrThrow } from '../../api/client.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import { entryIcon } from './ProjectFileTree.jsx'
import { scanProjectText } from '../../lib/projectTextScan.js'
import './ProjectSearch.css'

// Rows asked for at a time. A page the server cut short to answer promptly
// continues by itself, so each step shows this many rows unless the search
// has reached the end.
const PAGE_ROWS = 100
// Names listed from the file index while nothing is typed, or while the search
// for what is typed is still on its way.
const INDEX_ROWS = 50
// The longest phrase the server searches for at once (project_search.MAX_QUERY).
const MAX_QUERY = 1000

// Every file in the project (one recursive listing, bounded by the server):
// { files, truncated, searchable }. The tree's filter and the finder share it.
// `searchable`: the project's Möbius searches text itself.
export function useProjectFileIndex(source, enabled) {
  return useQuery({
    queryKey: source ? [...source.filesKey(''), 'recursive'] : ['projects', 'files', 'none'],
    queryFn: async ({ signal }) => {
      const data = await jsonOrThrow(await source.files('', { signal, recursive: true }), 'Files failed:')
      return { files: (data?.entries || []).filter(entry => entry.type !== 'directory'), truncated: !!data?.truncated, searchable: data?.searchable === true }
    },
    enabled,
    staleTime: 5_000,
  })
}

// Where the whole-project listing failed or was cut short: the files in the
// folders already opened in this browser tab, and the top level, so a file the
// tree can show is still found by name. A folder that finishes loading while
// the finder is open joins them.
function useOpenedFolderFiles(source, enabled) {
  const queryClient = useQueryClient()
  useQuery({
    queryKey: source.filesKey(''),
    queryFn: async ({ signal }) => jsonOrThrow(await source.files('', { signal }), 'Files failed:'),
    enabled,
  })
  const lastRef = useRef([])
  const listings = useSyncExternalStore(
    useCallback(onChange => queryClient.getQueryCache().subscribe(notifyManager.batchCalls(onChange)), [queryClient]),
    () => {
      const next = queryClient.getQueriesData({ queryKey: source.filesKey('').slice(0, -1) })
        .flatMap(([, data]) => (data?.entries ? [data.entries] : []))
      // The same listings must read as the same value, or React renders forever.
      if (next.length !== lastRef.current.length || next.some((entries, at) => entries !== lastRef.current[at])) lastRef.current = next
      return lastRef.current
    },
  )
  return useMemo(() => (enabled ? listings.flat().filter(entry => entry.type !== 'directory') : []), [enabled, listings])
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

// A line of text with its first match always in view: in a narrow row the
// text around the match is cut, never the match while it fits.
function HitText({ text, needle }) {
  const at = text.search(new RegExp(escapeRegExp(needle), 'i'))
  if (at < 0) return <code><span className="project-quick-open__after">{text}</span></code>
  const end = at + needle.length
  return (
    <code>
      {at > 0 && <span className="project-quick-open__before"><bdi>{text.slice(0, at)}</bdi></span>}
      <mark>{text.slice(at, end)}</mark>
      <span className="project-quick-open__after"><Highlighted text={text.slice(end)} needle={needle} /></span>
    </code>
  )
}

// `asked`: 'more' or 'retry' once the person asked for the rows on their way.
const IDLE = { query: '', source: null, names: [], lines: [], next: null, answered: false, busy: false, asked: null, error: '', limited: false }

// The results in hand with one more page: a file listed `again` (it changed
// between pages) replaces its earlier lines.
function withPage({ names, lines }, page) {
  return {
    names: [...names, ...(page?.names || [])],
    lines: [...(page?.again ? lines.filter(hit => hit.path !== page.again) : lines), ...(page?.lines || [])],
    next: page?.next || null,
    limited: !!page?.limited,
  }
}

// Searches the project for `query`. Each state names the query and source it
// was computed for (`query`, `source`), so a reader can tell results for what
// is typed now from ones still standing for an earlier query. Every page is
// shown as soon as it arrives; `searchOn` asks for the next rows, or again
// for the page that failed (`error`), from where the last one ended. `next`
// is null once every file was searched.
export function useProjectSearch(source, query, index) {
  const [state, setState] = useState(IDLE)
  const runRef = useRef(null)
  const needle = query.trim()
  // Who searches is known once the file list is in; without one, ask the server.
  const how = index.data ? (index.data.searchable ? 'server' : 'here') : index.isError ? 'server' : null
  // Searching from here goes through the file list, so a newer list searches again.
  const listed = how === 'here' ? index.data : null

  useEffect(() => {
    if (!needle || !source || !how) { setState(IDLE); return undefined }
    if (how === 'server' && needle.length > MAX_QUERY) {
      setState({ ...IDLE, query: needle, source, answered: true, error: `Search for up to ${MAX_QUERY.toLocaleString('en')} characters at a time.` })
      return undefined
    }
    const controller = new AbortController()
    const { signal } = controller
    let found = { names: [], lines: [], next: null }
    let running = false
    const show = more => { if (!signal.aborted) setState(value => ({ ...value, ...more })) }
    const run = async (asked = null) => {
      if (running) return
      running = true
      const goal = found.names.length + found.lines.length + PAGE_ROWS
      show({ busy: true, asked, error: '' })
      try {
        do {
          const page = how === 'here'
            ? await scanProjectText(source, listed, needle, signal)
            : await jsonOrThrow(await source.search(needle, found.next, { signal }), 'Search failed:')
          if (signal.aborted) return
          found = withPage(found, page)
          show({ ...found, answered: true, busy: !!found.next && found.names.length + found.lines.length < goal })
        } while (found.next && found.names.length + found.lines.length < goal)
      } catch (cause) {
        if (cause?.name === 'AbortError') return
        show({ busy: false, error: `Couldn’t search inside files. ${cause?.message || ''}`.trim() })
      } finally {
        running = false
      }
    }
    runRef.current = run
    setState({ ...IDLE, busy: true, query: needle, source })
    const timer = window.setTimeout(() => { void run() }, 250)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [how, listed, needle, source])

  const searchOn = useCallback(asked => { void runRef.current?.(asked) }, [])
  return { ...state, searchOn }
}

// The search to show for `needle` in `source`: the one run for exactly that
// query in that source, once it has a page. While a newer search is pending,
// an earlier query's results are not shown and cannot be opened. null until
// the search for `needle` has answered.
export function searchFor(search, needle, source) {
  if (!needle) return null
  return search?.answered && search.query === needle && search.source === source ? search : null
}

function fileRow(path, name) {
  return { key: path, entry: { name, path, type: 'file' }, path, line: null }
}

const NO_FILES = []

// The finder's rows for `needle`: file names that match, best first, then the
// lines of text inside files. `files` are those known before the search
// (`found`) answers; the ones it found itself are not listed twice.
export function quickOpenRows(files, needle, found) {
  const lower = needle.toLowerCase()
  const known = new Set(found?.names.map(row => row.path))
  const named = lower
    ? (files || []).filter(entry => !known.has(entry.path) && entry.path.toLowerCase().includes(lower))
      .sort((a, b) => Number(!a.name.toLowerCase().startsWith(lower)) - Number(!b.name.toLowerCase().startsWith(lower)) || a.path.length - b.path.length)
    : files || []
  return [
    ...(found?.names || []).map(row => fileRow(row.path, row.name)),
    ...named.slice(0, INDEX_ROWS).map(entry => ({ ...fileRow(entry.path, entry.name), entry })),
    ...(found?.lines || []).map(hit => ({ ...fileRow(hit.path, hit.name), key: `${hit.path}:${hit.line}`, line: hit.line, text: hit.text.trim() })),
  ]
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
  const partial = index.isError || !!index.data?.truncated
  const openedFiles = useOpenedFolderFiles(source, partial)
  const files = useMemo(() => {
    const listed = index.data?.files || []
    const paths = new Set(listed.map(entry => entry.path))
    return partial ? [...listed, ...openedFiles.filter(entry => !paths.has(entry.path))] : listed
  }, [index.data, partial, openedFiles])
  const search = useProjectSearch(source, query, index)
  const inputRef = useRef(null)
  const listRef = useRef(null)
  const needle = query.trim()
  // Only results found for what is typed now: Enter never opens a line found
  // for an earlier query while the search for this one is still running.
  const found = searchFor(search, needle, source)
  // Once the project's Möbius has been through every name, it knows more than
  // the file list, and what the list lacks no longer matters.
  const searchedHere = !!index.data && !index.data.searchable
  const allNames = !!found && !searchedHere && (found.lines.length > 0 || !found.next)
  const matches = useMemo(() => quickOpenRows(allNames ? NO_FILES : files, needle, found), [allNames, files, needle, found])
  const current = needle && search.query === needle && search.source === source ? search : null
  const searching = !!needle && (!current || current.busy)
  const listMatters = !allNames && !searching
  const listCut = listMatters && !index.isError && !!index.data?.truncated && (searchedHere || !!current?.error)
  const noneSoFar = needle && matches.length === 0 ? 'No matches so far. ' : ''
  const firstLine = matches.findIndex(row => row.line != null)
  const open = row => { onOpen(row.path, true, row.line); onClose() }
  // The button that asks for more stays while the rows it asked for are on
  // their way, so the keyboard stays on it.
  const canAsk = !!current && (current.busy ? !!current.asked : !!current.next || (!!current.error && needle.length <= MAX_QUERY))
  const asks = canAsk && (current.busy ? current.asked : current.error ? 'retry' : 'more')
  const rowsBefore = useRef(new Set())
  function askForMore() {
    if (current.busy) return
    rowsBefore.current = new Set(matches.map(row => row.key))
    // The file list, where it failed too, is asked for with the same press.
    if (index.isError) void index.refetch()
    current.searchOn(asks)
  }
  // When it goes, having brought the last rows, focus it still had goes to the
  // first row it brought.
  const moreRef = useRef(null)
  const lostFocus = useRef(false)
  const keepMore = useCallback(node => {
    if (!node) lostFocus.current = !!moreRef.current && moreRef.current === document.activeElement
    moreRef.current = node
  }, [])
  useLayoutEffect(() => {
    if (!lostFocus.current) return
    lostFocus.current = false
    const rows = listRef.current?.querySelectorAll('[role="option"]') || []
    const brought = matches.findIndex(row => !rowsBefore.current.has(row.key))
    ;(rows[brought] || rows[rows.length - 1] || inputRef.current)?.focus()
  })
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
        <div ref={listRef} className="project-quick-open__list" role="listbox" aria-label="Matching files and text">
          {index.isLoading && !needle ? <p className="project-quick-open__hint" role="status">Loading files…</p> : matches.length === 0 && found && !found.next && !found.error && !(listMatters && partial) ? <p className="project-quick-open__hint">No matches</p> : matches.map((row, position) => (
            <Fragment key={row.key}>
              {position === firstLine && <p className="project-quick-open__heading">In files</p>}
              <button type="button" role="option" aria-selected={position === cursor} className={`${position === cursor ? 'is-active' : ''}${row.line != null ? ' project-quick-open__hit' : ''}`} onMouseEnter={() => setCursor(position)} onClick={() => open(row)} title={row.path}>
                <span aria-hidden="true">{entryIcon(row.entry, 14)}</span>
                {row.line != null
                  ? <><span>{row.entry.name}</span><HitText text={row.text} needle={needle} /><small>{folderOf(row.path) ? `${folderOf(row.path)} · ` : ''}{row.line}</small></>
                  : <><span>{row.entry.name}</span><small>{folderOf(row.path)}</small></>}
              </button>
            </Fragment>
          ))}
          {searching && <p className="project-quick-open__hint" role="status">Searching inside files…</p>}
          {current?.error && <p className="project-quick-open__hint" role="alert">{current.error}</p>}
          {listMatters && index.isError && (
            <div className="project-quick-open__hint" role="alert">
              {index.data
                ? `${noneSoFar}Couldn’t update the list of files, so newer ones may be missing here.`
                : `Couldn’t list the whole project. Only files in the folders you have opened are ${needle ? 'searched by name' : 'shown'}.`}
              {asks !== 'retry' && <>{' '}<button type="button" disabled={index.isFetching} onClick={() => void index.refetch()}>{index.isFetching ? 'Trying…' : 'Try again'}</button></>}
            </div>
          )}
          {listCut && (
            <p className="project-quick-open__hint" role="status">
              {noneSoFar}This project has more files than one search covers. Open the file’s folder in Files, then search again.
            </p>
          )}
          {found?.limited && <p className="project-quick-open__hint">This project’s Möbius can’t search all its text yet, so some matches may be missing.</p>}
          {canAsk && (
            // Not `disabled` while busy: that would drop the focus.
            <button ref={keepMore} type="button" className="project-quick-open__more" aria-disabled={current.busy || undefined} onClick={askForMore}>
              {asks === 'retry' ? 'Try again' : 'Show more results'}
            </button>
          )}
        </div>
      </div>
    </div>,
    windowHost,
  )
}
