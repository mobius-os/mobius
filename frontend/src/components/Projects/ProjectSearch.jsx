/* The project's finder (Ctrl+P): file names first, then lines of text inside
   files, from one recursive file index. */
import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery } from '@tanstack/react-query'
import { jsonOrThrow } from '../../api/client.js'
import { entryIcon, extensionOf } from './ProjectFileTree.jsx'
import './ProjectSearch.css'

// Text search reads files one by one; keep it bounded so a large project
// cannot turn one query into hundreds of requests or megabytes of text.
export const TEXT_EXTS = new Set(['html', 'htm', 'css', 'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'json', 'jsonl', 'ndjson', 'ipynb', 'py', 'sh', 'bash', 'yml', 'yaml', 'toml', 'sql', 'rs', 'go', 'java', 'c', 'cpp', 'h', 'xml', 'svg', 'md', 'markdown', 'txt', 'csv', 'tsv', 'tex', 'gitignore'])
const MAX_SEARCHED_FILES = 150
const MAX_FILE_BYTES = 256 * 1024
const MAX_RESULTS = 300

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

// Searches every file name and the text of up to MAX_SEARCHED_FILES text
// files for `query`.
export function useProjectTextSearch(source, query, enabled = true) {
  const [state, setState] = useState({ status: 'idle', results: [], searched: 0, limited: false })
  const index = useProjectFileIndex(source, enabled && !!source)
  const needle = query.trim()

  useEffect(() => {
    const indexed = index.data?.files
    if (!enabled || !needle || !indexed) { setState({ status: 'idle', results: [], searched: 0, limited: false }); return undefined }
    const controller = new AbortController()
    const lower = needle.toLowerCase()
    const timer = window.setTimeout(async () => {
      setState(current => ({ ...current, status: 'searching' }))
      const results = []
      const candidates = indexed.filter(entry => TEXT_EXTS.has(extensionOf(entry.name)) && !(entry.size > MAX_FILE_BYTES))
      const files = candidates.slice(0, MAX_SEARCHED_FILES)
      for (const entry of indexed) {
        if (entry.path.toLowerCase().includes(lower)) results.push({ path: entry.path, entry, nameMatch: true, lines: [] })
      }
      for (const entry of files) {
        if (controller.signal.aborted || results.reduce((sum, row) => sum + row.lines.length, 0) >= MAX_RESULTS) break
        try {
          const res = await source.readFile(entry.path, { signal: controller.signal })
          // Some text formats (a notebook) are served as plain bytes.
          const text = (res.headers?.get?.('content-type') || '').includes('application/json')
            ? (await jsonOrThrow(res, 'Read failed:'))?.content
            : res.ok ? await res.text() : ''
          const lines = String(text || '').split('\n')
            .map((text, line) => ({ text, line }))
            .filter(row => row.text.toLowerCase().includes(lower))
            .slice(0, 50)
          if (!lines.length) continue
          const existing = results.find(row => row.path === entry.path)
          if (existing) existing.lines = lines
          else results.push({ path: entry.path, entry, nameMatch: false, lines })
        } catch (cause) {
          if (cause?.name === 'AbortError') return
        }
      }
      if (!controller.signal.aborted) {
        setState({ status: 'done', results, searched: files.length, limited: candidates.length > files.length })
      }
    }, 250)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [enabled, index.data, needle, source])

  return { ...state, index, needle }
}

// The finder (Ctrl+P): type part of a file name or some text; arrows move,
// Enter opens the file as one of the project's tabs.
export function ProjectQuickOpen({ source, onOpen, onClose }) {
  const [query, setQuery] = useState('')
  const [cursor, setCursor] = useState(0)
  const index = useProjectFileIndex(source, true)
  const text = useProjectTextSearch(source, query)
  const inputRef = useRef(null)
  const needle = query.trim()
  const matches = useMemo(() => {
    const lower = needle.toLowerCase()
    const files = index.data?.files || []
    const named = lower
      ? files.filter(entry => entry.path.toLowerCase().includes(lower))
        .sort((a, b) => Number(!a.name.toLowerCase().startsWith(lower)) - Number(!b.name.toLowerCase().startsWith(lower)) || a.path.length - b.path.length)
      : files
    const rows = named.slice(0, 50).map(entry => ({ key: entry.path, entry, path: entry.path, line: null }))
    if (lower && text.needle === needle) {
      for (const result of text.results) {
        for (const hit of result.lines) {
          if (rows.length >= 150) break
          rows.push({ key: `${result.path}:${hit.line}`, entry: result.entry, path: result.path, line: hit.line + 1, text: hit.text.trim().slice(0, 200) })
        }
      }
    }
    return rows
  }, [index.data, needle, text.needle, text.results])
  const searchingText = !!needle && text.status !== 'done'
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
          {index.isLoading ? <p className="project-quick-open__hint" role="status">Loading files…</p> : matches.length === 0 && !searchingText ? <p className="project-quick-open__hint">No matches</p> : matches.map((row, position) => (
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
          {searchingText && <p className="project-quick-open__hint" role="status">Searching inside files…</p>}
        </div>
      </div>
    </div>,
    document.body,
  )
}
