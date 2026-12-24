// CANONICAL DIFF VIEWER: copy this entire folder verbatim. It imports only
// React and its own flat sibling modules. Styles ship as a JavaScript string
// because the mini-app compiler rejects CSS side-output.

import { useEffect, useId, useMemo, useRef, useState } from 'react'
import DiffView from './DiffView.jsx'
import { decodeGitPath, parseUnifiedDiff } from './parseUnifiedDiff.js'
import { ensureDiffViewerStyles } from './styles.js'

ensureDiffViewerStyles()

// Eight files still scan as one compact list. Above that, showing six gives a
// useful sample while keeping the explicit “Show all” control in the viewport.
const EXPAND_THRESHOLD = 8
const COLLAPSED_COUNT = 6

const KIND_LABELS = {
  A: 'new',
  C: 'copied',
  D: 'deleted',
  R: 'renamed',
  T: 'type changed',
}

export function splitPath(path) {
  const value = String(path || '')
  const slash = value.lastIndexOf('/')
  if (slash < 0) return { dir: '', base: value }
  return { dir: value.slice(0, slash), base: value.slice(slash + 1) }
}

// RTL left-truncation reorders neutrals at BOTH ends. The LRM anchors LEADING
// punctuation (.github, /etc) so it stays in path order; the trailing separator
// is handled structurally below. Verified by render — dropping either one moves
// the slash to the wrong side.
export function bidiSafeDirectory(dir) {
  return dir ? `\u200E${dir}` : ''
}

function FilePath({ path }) {
  const { dir, base } = splitPath(path)
  return (
    <span className="file-diff-list__path" title={path}>
      {dir ? (
        <span className="file-diff-list__dir">{bidiSafeDirectory(dir)}</span>
      ) : null}
      {/* The slash MUST stay outside the RTL truncation span: inside it, the
          trailing neutral is reordered to the visual start ("/srcApp.jsx"). */}
      {dir ? <span className="file-diff-list__separator">/</span> : null}
      <span className="file-diff-list__basename">{base}</span>
    </span>
  )
}

function FileStat({ insertions, deletions }) {
  if (typeof insertions !== 'number' && typeof deletions !== 'number') return null
  return (
    <span
      className="file-diff-list__stat"
      role="img"
      aria-label={`${insertions || 0} additions, ${deletions || 0} deletions`}
    >
      <span className="file-diff-list__add">+{insertions || 0}</span>
      {/* U+2212 is a real minus sign; a hyphen is shorter and misreads in stats. */}
      <span className="file-diff-list__delete">−{deletions || 0}</span>
    </span>
  )
}

function takeQueuedIndex(queues, path, used) {
  const queue = queues.get(path)
  while (queue?.length) {
    const index = queue.shift()
    if (!used.has(index)) return index
  }
  return undefined
}

/**
 * Build ordered rows, preserving summary counts and exact parsed-path bodies.
 * A summary path is read as Git prints it (quoted when unusual) unless the
 * summary is marked `literal`: a path taken from NUL-delimited output, whose
 * name may itself begin and end with a quote or a space.
 */
export function buildFileRows(files, summaryOverrides) {
  const parsedFiles = Array.isArray(files) ? files : []
  if (!Array.isArray(summaryOverrides) || summaryOverrides.length === 0) {
    return parsedFiles.map((file, index) => ({
      key: `${index}:${file?.path || ''}`,
      path: file?.path || file?.newPath || file?.oldPath || 'Unknown file',
      status: file?.status || 'M',
      insertions: file?.insertions,
      deletions: file?.deletions,
      file,
    }))
  }

  const summaries = summaryOverrides.map((summary) => ({
    summary,
    path: (summary?.literal ? summary.path : decodeGitPath(summary?.path)) || 'Unknown file',
  }))
  const exactQueues = new Map()
  parsedFiles.forEach((file, index) => {
    if (!file?.path) return
    const queue = exactQueues.get(file.path) || []
    queue.push(index)
    exactQueues.set(file.path, queue)
  })

  const matchedIndexes = Array(summaries.length)
  const used = new Set()

  // Reserve every canonical file.path match before aliases are considered. An
  // oldPath collision can therefore never steal another row's exact diff body.
  summaries.forEach(({ path }, index) => {
    const parsedIndex = takeQueuedIndex(exactQueues, path, used)
    if (parsedIndex === undefined) return
    matchedIndexes[index] = parsedIndex
    used.add(parsedIndex)
  })

  // Rename/copy aliases are only a recovery path for a genuine canonical miss.
  summaries.forEach(({ path }, summaryIndex) => {
    if (matchedIndexes[summaryIndex] !== undefined) return
    const parsedIndex = parsedFiles.findIndex((file, index) => (
      !used.has(index) && (file?.newPath === path || file?.oldPath === path)
    ))
    if (parsedIndex < 0) return
    matchedIndexes[summaryIndex] = parsedIndex
    used.add(parsedIndex)
  })

  return summaries.map(({ summary, path }, index) => {
    const parsedIndex = matchedIndexes[index]
    const file = parsedIndex === undefined ? undefined : parsedFiles[parsedIndex]
    return {
      key: `${index}:${path}`,
      path,
      status: summary?.status || file?.status || 'M',
      insertions: typeof summary?.insertions === 'number'
        ? summary.insertions
        : file?.insertions,
      deletions: typeof summary?.deletions === 'number'
        ? summary.deletions
        : file?.deletions,
      file,
    }
  })
}

export function collapseFileRows(rows, showAll = false) {
  const allRows = Array.isArray(rows) ? rows : []
  const collapsed = allRows.length > EXPAND_THRESHOLD && !showAll
  return {
    collapsed,
    visibleRows: collapsed ? allRows.slice(0, COLLAPSED_COUNT) : allRows,
  }
}

export function expandedFileKeys(rows, expanded) {
  return new Set(expanded ? rows.map(row => row.key) : [])
}

export function filePreviewState(row, truncated, truncatedTail) {
  const hasTextDiff = (row?.file?.hunks?.length || 0) > 0
  if (
    truncated
    && (!row?.file || (truncatedTail && !row.file.binary && !hasTextDiff))
  ) return 'truncated'
  if (!row?.file) return 'unavailable'
  if (row.file.binary || hasTextDiff) return 'diff'
  return 'empty'
}

/** The parsed body of one file's own diff, matched to its row's path. */
export function fileFromOwnDiff(text, path) {
  const parsed = parseUnifiedDiff(text)
  return parsed.find(file => file?.path === path || file?.newPath === path) || parsed[0]
}

function FileRow({ row, open, panelId, truncated, truncatedTail, loaded, onToggle, renderPanel, renderActions }) {
  const kind = row.file?.binary
    ? 'bin'
    : KIND_LABELS[String(row.status || '').charAt(0).toUpperCase()]
  // A file the combined diff left out (or cut) shows its own diff once loaded.
  const shown = loaded?.status === 'done' ? { ...row, file: loaded.file } : row
  const previewState = loaded?.status === 'loading' ? 'loading'
    : loaded?.status === 'error' ? 'load-error'
    : loaded?.status === 'done' ? filePreviewState(shown, loaded.truncated, loaded.truncated)
    : filePreviewState(row, truncated, truncatedTail)
  const tail = loaded?.status === 'done' ? loaded.truncated : truncatedTail
  const actions = renderActions?.(row, open)
  const toggle = (
    <button
      type="button"
      className="file-diff-list__row"
      aria-expanded={open}
      aria-controls={open ? panelId : undefined}
      onClick={onToggle}
    >
      <span className="file-diff-list__caret" aria-hidden="true" />
      <FilePath path={row.path} />
      <span className="file-diff-list__meta">
        {kind ? <span className="file-diff-list__kind">{kind}</span> : null}
        {row.file?.binary ? null : (
          <FileStat insertions={row.insertions} deletions={row.deletions} />
        )}
      </span>
    </button>
  )

  return (
    <li className="file-diff-list__item" data-path={row.path}>
      {actions ? <div className="file-diff-list__head">{toggle}{actions}</div> : toggle}
      {open ? (
        <div className="file-diff-list__panel" id={panelId}>
          {renderPanel ? renderPanel(row) : previewState === 'loading' ? (
            <p className="file-diff-list__message" role="status">Loading this file’s changes…</p>
          ) : previewState === 'load-error' ? (
            <p className="file-diff-list__message">
              Couldn’t load this file’s changes. Close and reopen it to try again.
            </p>
          ) : previewState === 'truncated' ? (
            <p className="file-diff-list__message">
              Diff not shown — this update is large; the full change still applies.
            </p>
          ) : previewState === 'unavailable' ? (
            <p className="file-diff-list__message">
              Diff unavailable — the file summary is still available.
            </p>
          ) : (
            <>
              <DiffView file={shown.file} />
              {tail ? (
                <p className="file-diff-list__note">
                  Diff truncated here — the full change still applies.
                </p>
              ) : null}
            </>
          )}
        </div>
      ) : null}
    </li>
  )
}

/**
 * Render parsed files with optional ordered per-path summary overrides.
 * Overrides supply authoritative counts and can represent files omitted from a
 * truncated diff; apps with only diff text can pass `files` alone. With
 * `loadFileDiff(path)` (resolving to that file's raw unified diff), a file the
 * truncated diff left out or cut loads its own diff when opened.
 * `renderPanel(row)` draws an open file itself (one read only when opened, say)
 * and `renderActions(row, open)` puts buttons at the end of its row.
 */
export default function FileDiffList({
  files,
  summaryOverrides,
  diffTruncated = false,
  expansionCommand = null,
  initiallyOpenFirst = false,
  loadFileDiff = null,
  renderPanel = null,
  renderActions = null,
}) {
  const parsedFiles = useMemo(() => (Array.isArray(files) ? files : []), [files])
  const rows = useMemo(
    () => buildFileRows(parsedFiles, summaryOverrides),
    [parsedFiles, summaryOverrides],
  )
  const [openFiles, setOpenFiles] = useState(() => (
    initiallyOpenFirst && rows[0] ? new Set([rows[0].key]) : new Set()
  ))
  const [showAll, setShowAll] = useState(false)
  const [loadedFiles, setLoadedFiles] = useState(() => new Map())
  const listId = useId()
  const lastParsedFile = parsedFiles.at(-1)
  const { collapsed, visibleRows } = collapseFileRows(rows, showAll)

  // New rows or a new loader start a new generation; a load still in flight
  // from an earlier one must not settle into it (another update's file).
  const loadGeneration = useRef(0)
  useEffect(() => {
    loadGeneration.current += 1
    setLoadedFiles(new Map())
  }, [rows, loadFileDiff])

  function needsOwnDiff(row) {
    // Left out of the combined diff, or the file the cut landed in.
    if (!loadFileDiff || !diffTruncated) return false
    return !row.file || row.file === lastParsedFile
  }

  async function loadOwnDiff(row) {
    const current = loadedFiles.get(row.key)
    if (current && current.status !== 'error') return
    const generation = loadGeneration.current
    const settle = value => {
      if (loadGeneration.current === generation) setLoadedFiles(map => new Map(map).set(row.key, value))
    }
    settle({ status: 'loading' })
    try {
      const result = await loadFileDiff(row.path)
      settle({ status: 'done', file: fileFromOwnDiff(result?.diff, row.path), truncated: !!result?.truncated })
    } catch {
      settle({ status: 'error' })
    }
  }

  useEffect(() => {
    if (!expansionCommand) return
    setOpenFiles(expandedFileKeys(rows, expansionCommand.expanded === true))
    if (expansionCommand.expanded === true) setShowAll(true)
  }, [expansionCommand, rows])

  useEffect(() => {
    if (!initiallyOpenFirst || !rows[0]) return
    setOpenFiles(current => current.size > 0 ? current : new Set([rows[0].key]))
  }, [initiallyOpenFirst, rows])

  function toggleFile(row) {
    const key = row.key
    if (!openFiles.has(key) && needsOwnDiff(row)) loadOwnDiff(row)
    setOpenFiles((current) => {
      const next = new Set(current)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  if (rows.length === 0) return null

  return (
    <div className="file-diff-list">
      <ul className="file-diff-list__files">
        {visibleRows.map((row, index) => {
          const panelId = `${listId}-file-diff-${index}`
          return (
            <FileRow
              key={row.key}
              row={row}
              open={openFiles.has(row.key)}
              panelId={panelId}
              truncated={diffTruncated}
              truncatedTail={diffTruncated && row.file === lastParsedFile}
              loaded={loadedFiles.get(row.key)}
              onToggle={() => toggleFile(row)}
              renderPanel={renderPanel}
              renderActions={renderActions}
            />
          )
        })}
      </ul>
      {collapsed ? (
        <button
          type="button"
          className="file-diff-list__more"
          onClick={() => setShowAll(true)}
        >
          Show all {rows.length} files
        </button>
      ) : null}
      {rows.length > EXPAND_THRESHOLD && showAll ? (
        <button
          type="button"
          className="file-diff-list__more"
          onClick={() => setShowAll(false)}
        >
          Show fewer
        </button>
      ) : null}
    </div>
  )
}
