/* A project's History (lib/projectHistory.js): the list of its changes, a
   step in the project's sidebar below Files (optionally only one file's
   changes, from that file's ••• menu), and one change opened in the project's
   main area, every file it touched with its diff against how it was just
   before, and Undo this change for someone who may edit. Its rows and labels
   are the sidebar's (Drawer.css), its header and banner the file pane's, its
   diffs those Changes shows (ProjectChangeDiff.jsx); Undo asks in Möbius's
   confirmation. */
import { useEffect, useMemo, useRef, useState } from 'react'
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import { HISTORY_PAGE, listChanges, readChange, undoChangeFiles } from '../../api/projectHistory.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { formatTime } from '../../lib/dateTimeFormat.js'
import { gitStatusPresentation } from '../../lib/projectGit.js'
import {
  changeSentence, changeWhat, changeWhen, followProjectChanges, groupByDay, undoChange, undoPlan,
} from '../../lib/projectHistory.js'
import DiffView from '../DiffView/DiffView.jsx'
import { parseUnifiedDiff } from '../DiffView/parseUnifiedDiff.js'
import { ChangeLineCounts, SplitDiff } from './ProjectChangeDiff.jsx'
import './ProjectNewDialog.css'
import './ProjectHistory.css'

const baseName = path => String(path || '').split('/').pop()
const capitalized = text => text.charAt(0).toUpperCase() + text.slice(1)

export const historyKey = projectId => ['projects', 'history', String(projectId)]

export function historyListQuery(projectId, path = null) {
  return {
    queryKey: [...historyKey(projectId), 'list', path || ''],
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (last?.truncated ? pages.length * HISTORY_PAGE : undefined),
    queryFn: ({ pageParam, signal }) => listChanges(projectId, { path, offset: pageParam, signal }),
  }
}

export function historyChangeQuery(projectId, entryId) {
  return {
    queryKey: [...historyKey(projectId), 'change', String(entryId)],
    enabled: entryId != null,
    queryFn: ({ signal }) => readChange(projectId, entryId, { signal }),
  }
}

/** Reads History again whenever the project's files change, whoever changed
 *  them: the owner's event stream (Shell.jsx) and a member's change stream
 *  (lib/projectLive.js) both announce it as `mobius:project-change`; a burst
 *  of them is one read (followProjectChanges). */
export function useHistoryFollowsChanges(projectId, active) {
  const queryClient = useQueryClient()
  useEffect(() => {
    if (!active || typeof window === 'undefined') return undefined
    return followProjectChanges(window, projectId, () => {
      void queryClient.invalidateQueries({ queryKey: historyKey(projectId) })
    })
  }, [active, projectId, queryClient])
}

/** The sidebar's History level: changes newest first under their day, one
 *  row each ("Ana’s agent changed 4 files · 09:20"). `path` keeps only that
 *  file's changes, shown as a chip that `onShowAll` removes. */
export function HistoryList({ projectId, path = null, viewer, selectedId = null, now = Date.now(), onOpen, onShowAll }) {
  const query = useInfiniteQuery(historyListQuery(projectId, path))
  const entries = useMemo(() => (query.data?.pages || []).flatMap(page => page?.entries || []), [query.data])
  const name = baseName(path)
  return (
    <>
      {path && (
        <div className="project-history__filter">
          <span className="project-new__chip" title={path}>
            <span>{name}</span>
            <button type="button" aria-label={`Only ${name}. Show all files`} onClick={onShowAll}><X size={12} aria-hidden="true" /></button>
          </span>
        </div>
      )}
      {query.isPending ? <p className="project-nav__empty" role="status">Reading History…</p>
        : query.isError ? (
          <div className="project-nav__empty" role="alert">
            <p>{query.error?.message || 'History is unavailable.'}</p>
            <button type="button" onClick={() => query.refetch()}>Try again</button>
          </div>
        ) : entries.length === 0 ? (
          <p className="project-nav__empty">{path ? `Changes to ${name} show here.` : 'Changes to this project’s files show here, newest first.'}</p>
        ) : groupByDay(entries, now).map((group, index) => (
          <section key={`${index}:${group.day}`} className="project-nav__group project-history__day" aria-label={group.day}>
            <h3 className="drawer__label">{group.day}</h3>
            {group.entries.map(entry => {
              const active = String(entry.id) === String(selectedId)
              const sentence = changeSentence(entry, viewer)
              return (
                <button
                  key={entry.id}
                  type="button"
                  className={`drawer__item project-nav__row${active ? ' drawer__item--active' : ''}`}
                  aria-current={active ? 'true' : undefined}
                  aria-label={`${sentence}, ${changeWhen(entry, now)}`}
                  onClick={() => onOpen(entry.id)}
                >
                  <span className="drawer__item-text">{sentence}</span>
                  <span className="drawer__item-count">{formatTime(entry.last_at)}</span>
                </button>
              )
            })}
          </section>
        ))}
      {query.hasNextPage && (
        <button type="button" className="drawer__item project-nav__row" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>
          <span className="drawer__item-text">{query.isFetchingNextPage ? 'Loading…' : 'Show more'}</span>
        </button>
      )}
    </>
  )
}

// One file of an opened change: its letter (M, A, D), path and line counts,
// then its diff: inline in a narrow project, side by side in a wide one.
function ChangeFile({ file, compact }) {
  const parsed = useMemo(() => parseUnifiedDiff(file.patch || '')[0], [file.patch])
  const { code, label } = gitStatusPresentation(file.status)
  const hunks = parsed?.hunks?.length ? parsed : null
  let body = null
  if (file.folder) body = <p>{file.status === 'deleted' ? 'This folder was deleted.' : `This folder was renamed from ${file.prior_path}.`}</p>
  else if (!file.kept) body = <p>What this file held before is no longer kept.</p>
  else if (file.binary) body = <p>Binary file — no preview</p>
  else if (hunks) body = compact ? <DiffView file={hunks} /> : <SplitDiff file={hunks} labels={['Before', 'After']} />
  else if (file.truncated) body = <p>This file is too large to show here.</p>
  else if (file.status !== 'renamed') body = <p>No text changed.</p>
  return (
    <section className="project-history__file" aria-label={file.path}>
      <div className="project-history__file-head">
        <span className={`project-finder__git-badge project-finder__git-badge--${file.status}`} title={label}>{code}</span>
        <span className="project-history__file-name" title={file.path}>{file.path}</span>
        {!file.folder && !file.binary && <ChangeLineCounts additions={file.additions} deletions={file.deletions} />}
      </div>
      {file.status === 'renamed' && !file.folder && <p>Renamed from {file.prior_path}.</p>}
      {body}
      {hunks && file.truncated && <p>Diff truncated for this large file.</p>}
    </section>
  )
}

/** One change in the project's main area: who did what and when, its files'
 *  diffs, and Undo this change for someone who may edit (`canEdit`). A file
 *  changed between confirming and the undo landing undoes nothing and says
 *  so in the file pane's "changed elsewhere" banner. `onUndone({ entryId,
 *  paths })` opens the undo's own change. */
export function HistoryChange({ projectId, entryId, viewer, canEdit, compact = false, now = Date.now(), onUndone }) {
  const queryClient = useQueryClient()
  const query = useQuery(historyChangeQuery(projectId, entryId))
  // The file that changed before an undo landed: nothing was undone.
  const [changedPath, setChangedPath] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => { setChangedPath(null); setError('') }, [entryId])
  const change = query.data
  // Undo's button leaves when it lands, so focus moves on: to Load latest
  // when nothing was undone, else to this change, which becomes the undo's.
  const sectionRef = useRef(null)
  const loadLatestRef = useRef(null)
  useEffect(() => { if (changedPath != null) loadLatestRef.current?.focus({ preventScroll: true }) }, [changedPath])

  async function undo() {
    setError('')
    try {
      const outcome = await undoChange({
        change,
        viewer,
        confirm: confirmDialog,
        // Busy once confirmed: while it asks, Cancel hands focus back to Undo.
        send: body => { setBusy(true); return undoChangeFiles(projectId, change.id, body) },
      })
      if (outcome.status === 'cancelled') return
      // Read again behind the result rather than before it.
      const id = String(projectId)
      void queryClient.invalidateQueries({ queryKey: historyKey(projectId) })
      void queryClient.invalidateQueries({ queryKey: ['projects', 'files', id] })
      void queryClient.invalidateQueries({ queryKey: ['projects', 'git', id] })
      if (outcome.status === 'changed') setChangedPath(outcome.path || '')
      else {
        sectionRef.current?.focus({ preventScroll: true })
        onUndone?.(outcome)
      }
    } catch (cause) {
      setError(cause?.message || 'Couldn’t undo this change.')
    } finally {
      setBusy(false)
    }
  }

  let pane
  if (!change) {
    pane = query.isError ? (
      <div className="projects-empty" role="alert">
        <p>{query.error?.message || 'This change is unavailable.'}</p>
        <button type="button" onClick={() => query.refetch()}>Try again</button>
      </div>
    ) : <p className="projects-empty" role="status">Opening this change…</p>
  } else {
    const { files } = undoPlan(change)
    const total = files.reduce((sum, file) => ({
      additions: sum.additions + (file.additions || 0), deletions: sum.deletions + (file.deletions || 0),
    }), { additions: 0, deletions: 0 })
    pane = (
      <>
        <header className="project-finder__pane-head">
          <div className="project-finder__pane-title">
            <strong>{compact ? capitalized(changeWhat(change, viewer)) : changeSentence(change, viewer)}</strong>
            <small>{changeWhen(change, now)}</small>
          </div>
          {!compact && files.length > 0 && <ChangeLineCounts {...total} />}
          <div className="project-finder__pane-actions">
            {canEdit && changedPath == null && (
              <button type="button" className="project-history__undo" disabled={busy} onClick={() => void undo()}>
                {busy ? 'Undoing…' : 'Undo this change'}
              </button>
            )}
          </div>
        </header>
        {changedPath != null && (
          <div className="project-finder__conflict" role="alert">
            <div>
              <strong>{changedPath ? `${baseName(changedPath)} changed elsewhere` : 'A file changed elsewhere'}</strong>
              <span>Nothing was undone.</span>
            </div>
            <div>
              <button type="button" ref={loadLatestRef} onClick={() => { setChangedPath(null); void query.refetch() }}>Load latest</button>
            </div>
          </div>
        )}
        {error && <p className="projects-error" role="alert">{error}</p>}
        <div className="project-finder__surface">
          <div className="project-history__change">
            {change.files.map(file => <ChangeFile key={`${file.prior_path || ''}>${file.path}`} file={file} compact={compact} />)}
          </div>
        </div>
      </>
    )
  }
  return (
    <section ref={sectionRef} tabIndex={-1} className="project-finder project-finder--in-project project-history" aria-label={change ? changeSentence(change, viewer) : 'Change'}>
      <div className="project-finder__body">
        <div className="project-finder__pane">{pane}</div>
      </div>
    </section>
  )
}
