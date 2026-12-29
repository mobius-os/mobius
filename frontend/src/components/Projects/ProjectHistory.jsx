/* A project's Changes: the versions Möbius saves by itself, each with
   who made it and Undo (ProjectVersionList, in the project's sidebar), and one
   of them opened as a tab, its files before and after (ProjectVersionView). */
import { Fragment, useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import FoldVertical from 'lucide-react/dist/esm/icons/fold-vertical.mjs'
import Redo2 from 'lucide-react/dist/esm/icons/redo-2.mjs'
import SquareArrowOutUpRight from 'lucide-react/dist/esm/icons/square-arrow-out-up-right.mjs'
import Undo2 from 'lucide-react/dist/esm/icons/undo-2.mjs'
import UnfoldVertical from 'lucide-react/dist/esm/icons/unfold-vertical.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import {
  asideText, clashText, fileCountLabel, listedVersions, projectHistoryKey, undoNote, versionAuthor, versionDetail,
  versionTotals,
} from '../../lib/projectHistory.js'
import { formatRelativeTime } from '../../lib/relativeTime.js'
import FileDiffList from '../DiffView/FileDiffList.jsx'
import Spinner from '../ui/Spinner.jsx'
import Button from '../ui/Button.jsx'
import Notice from '../ui/Notice.jsx'
import { useDiffLayout } from './DiffLayout.jsx'
import { ChangeLineCounts, ProjectFileDiff } from './ProjectChangeDiff.jsx'
import { entryIcon } from './ProjectFileTree.jsx'
import ProjectToolbar, { ToolbarActions, ToolbarButton } from './ProjectToolbar.jsx'
import useNarrowerThan from './useNarrowerThan.js'
import './ProjectHistory.css'

// Two columns of code need this much room; narrower reads inline.
const SPLIT_WIDTH = 680
// A change of up to this many files opens with all of them read at once; a
// larger one with its first.
const FILES_OPEN = 8
const STATUS_LETTER = { added: 'A', deleted: 'D', modified: 'M' }

const undoable = version => !version.first && version.file_count > 0
const savedAt = version => new Date(version.at * 1000).toISOString()

/** Undo a version, or put an undone one back. `note` says why the last one did
 *  not happen, or not wholly, beside the version it was about. */
export function useVersionUndo(projectId) {
  const queryClient = useQueryClient()
  const [busy, setBusy] = useState('')
  const [note, setNote] = useState(null) // { id, text }
  async function toggle(version) {
    if (busy) return true
    setBusy(version.id); setNote(null)
    try {
      const done = await jsonOrThrow(await api.projects.undoVersion(projectId, version.undone_by || version.id), 'Undo failed:')
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: projectHistoryKey(projectId) }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'files', projectId] }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'git', projectId] }),
      ])
      const text = undoNote(version, done)
      if (text) setNote({ id: version.id, text })
      return !text
    } catch (cause) {
      setNote({ id: version.id, text: cause?.code === 'changed_since' ? clashText(cause.detail || {}) : cause?.message || 'Could not undo this change.' })
      return false
    } finally { setBusy('') }
  }
  return { busy, note, toggle, dismiss: () => setNote(null) }
}

// `working` are the project's chats whose agent is at work now: their change
// is saved, and can be undone, once it is done.
export function ProjectVersionList({ history, working = [], activeId, showFiles, undo, canUndo = true, onOpen }) {
  const versions = listedVersions(history.data?.pages)
  const paused = !!history.data?.pages?.[0]?.paused
  return (
    <div className="project-tree project-versions" role="group" aria-label="Changes">
      {paused && (
        <p className="project-finder__hint project-versions__paused" role="status">Storage is low, so new changes aren’t being saved here right now. They will be once there is room.</p>
      )}
      {working.map(chat => (
        <div key={chat.id} className="project-tree__row project-change-diff project-versions__row" style={{ '--tree-depth': 0 }}>
          <span className="project-tree__main">
            <span className="project-tree__name"><span className="project-versions__title">{chat.title || 'New chat'}</span><small>Your agent is working</small></span>
            <Spinner size={14} />
          </span>
        </div>
      ))}
      {versions.map(version => {
        const active = version.id === activeId
        const action = version.undone_by ? 'Put back' : 'Undo'
        const Icon = version.undone_by ? Redo2 : Undo2
        return (
          <Fragment key={version.id}>
            <div className={`project-tree__row project-change-diff project-versions__row${active ? ' project-tree__row--active' : ''}${version.undone_by ? ' project-versions__row--undone' : ''}`} style={{ '--tree-depth': 0 }}>
              <button type="button" className="project-tree__main" aria-current={active ? 'true' : undefined} title={formatRelativeTime(savedAt(version))} onClick={() => onOpen(version.id)}>
                <span className="project-tree__name"><span className="project-versions__title">{version.title}</span><small>{versionDetail(version)}</small></span>
                {!version.first && <ChangeLineCounts {...versionTotals(version)} />}
              </button>
              {canUndo && undoable(version) && (
                <button
                  type="button"
                  className="project-change-diff__undo"
                  disabled={!!undo.busy}
                  aria-label={`${action} ${version.title}`}
                  title={action}
                  // What did not happen is explained with the change itself.
                  onClick={async () => { if (!(await undo.toggle(version))) onOpen(version.id) }}
                >
                  {undo.busy === version.id ? <Spinner size={14} /> : <Icon size={14} aria-hidden="true" />}
                </button>
              )}
            </div>
            {active && showFiles && !version.first && version.files.length > 1 && version.files.map(file => (
              <div key={file.path} className="project-tree__row project-change-diff" style={{ '--tree-depth': 1 }}>
                <button type="button" className="project-tree__main" title={file.path} onClick={() => onOpen(version.id, file.path)}>
                  <span className="project-tree__icon" aria-hidden="true">{entryIcon({ type: 'file', name: file.path }, 15)}</span>
                  <span className="project-tree__name"><span className={file.status === 'deleted' ? 'project-change-diff__deleted' : undefined}>{file.path.split('/').pop()}</span></span>
                  <ChangeLineCounts {...file} />
                </button>
              </div>
            ))}
          </Fragment>
        )
      })}
      {history.isSuccess && versions.length === 0 && working.length === 0 && !paused && (
        <p className="project-finder__hint">Changes appear here by themselves, and each one can be undone.</p>
      )}
      {history.hasNextPage && <button type="button" className="project-versions__more" disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>{history.isFetchingNextPage ? 'Loading…' : 'Show older changes'}</button>}
    </div>
  )
}

// `jump` ({ path, key }) scrolls to one of the version's files.
export function ProjectVersionView({ projectId, versionId, history, undo, canUndo = true, jump, onOpenFile }) {
  const [node, setNode] = useState(null)
  const narrow = !!useNarrowerThan(node, SPLIT_WIDTH)
  const [layout, layouts] = useDiffLayout(narrow)
  const [whole, setWhole] = useState(() => new Set())
  const [foldable, setFoldable] = useState(() => new Set())
  const [expansion, setExpansion] = useState(null)
  const query = useQuery({
    queryKey: [...projectHistoryKey(projectId), 'version', versionId],
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.version(projectId, versionId, { signal }), 'Change failed:'),
    placeholderData: () => history.data?.pages.flatMap(page => page.versions).find(row => row.id === versionId),
    staleTime: 5_000,
  })
  const version = query.data
  // A version never changes, so its files keep their rows (and which are open).
  const rows = useMemo(() => (version?.files || []).map(file => ({
    path: file.path, literal: true, status: STATUS_LETTER[file.status], insertions: file.additions, deletions: file.deletions,
  })), [version?.id, version?.files.length]) // eslint-disable-line react-hooks/exhaustive-deps
  const few = rows.length > 0 && rows.length <= FILES_OPEN
  useEffect(() => { if (few) setExpansion({ expanded: true }) }, [few])
  useEffect(() => {
    if (!jump || !node || !rows.length) return undefined
    if (!few) setExpansion({ expanded: true })
    const frame = requestAnimationFrame(() => [...node.querySelectorAll('[data-path]')].find(row => row.dataset.path === jump.path)?.scrollIntoView({ block: 'start' }))
    return () => cancelAnimationFrame(frame)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jump?.key, !!node, rows.length])

  if (!version) {
    return <div ref={setNode} className="project-document__empty" role={query.isError ? 'alert' : 'status'}>
      {query.isError ? <><p>{query.error?.message || 'This change is unavailable.'}</p><Button variant="outline" onClick={() => query.refetch()}>Try again</Button></> : <p>Opening change…</p>}
    </div>
  }
  const undone = !!version.undone_by
  const Icon = undone ? Redo2 : Undo2
  const label = undone ? 'Put back' : 'Undo'
  const note = undo.note?.id === version.id ? undo.note : null
  const aside = asideText(version)
  const hidden = version.file_count - version.files.length
  const expanded = expansion?.expanded === true
  // How the files are read: buttons where there is room, in the bar's menu where there is not.
  const views = rows.length > 1 ? [...layouts, {
    id: 'expand', label: expanded ? 'Collapse all files' : 'Expand all files', Icon: expanded ? FoldVertical : UnfoldVertical,
    onClick: () => setExpansion({ expanded: !expanded }),
  }] : layouts
  const toggleWhole = path => setWhole(current => {
    const next = new Set(current)
    if (!next.delete(path)) next.add(path)
    return next
  })
  const noteFoldable = (path, folds) => setFoldable(current => {
    if (current.has(path) === folds) return current
    const next = new Set(current)
    if (folds) next.add(path)
    else next.delete(path)
    return next
  })
  const actions = ({ path, status }, open) => (
    <span className="project-version__file-actions">
      {open && foldable.has(path) && (
        <button type="button" aria-pressed={whole.has(path)} aria-label={`${whole.has(path) ? 'Show only what changed' : 'Show the whole file'}: ${path}`} title={whole.has(path) ? 'Show only what changed' : 'Show the whole file'} onClick={() => toggleWhole(path)}>
          {whole.has(path) ? <FoldVertical size={15} aria-hidden="true" /> : <UnfoldVertical size={15} aria-hidden="true" />}
        </button>
      )}
      {status !== 'D' && (
        <button type="button" aria-label={`Open ${path}`} title="Open this file" onClick={() => onOpenFile(path)}><SquareArrowOutUpRight size={15} aria-hidden="true" /></button>
      )}
    </span>
  )
  return (
    <section ref={setNode} className={`project-version${undone ? ' project-version--undone' : ''}`} aria-label={version.title}>
      <ProjectToolbar>
        <div className="project-version__title">
          <strong>{version.title}</strong>
          <span>{undone ? 'Undone' : version.first ? '' : `${versionAuthor(version)} · `}{undone ? ' · ' : ''}{fileCountLabel(version.file_count)} · {formatRelativeTime(savedAt(version))}</span>
        </div>
        <div className="project-toolbar__end">
          {!version.first && <ChangeLineCounts {...versionTotals(version)} />}
          <div className="project-toolbar__group project-toolbar__wide" role="group" aria-label="Files view">
            {views.map(({ id, label: name, Icon: ViewIcon, checked, onClick }) => <ToolbarButton key={id} label={name} Icon={ViewIcon} aria-pressed={checked} onClick={onClick} />)}
          </div>
          {canUndo && undoable(version) && (
            <ToolbarButton action disabled={!!undo.busy} onClick={() => void undo.toggle(version)}>
              {undo.busy === version.id ? <Spinner size={14} /> : <Icon size={14} aria-hidden="true" />} {label}
            </ToolbarButton>
          )}
          <ToolbarActions actions={views.map(view => ({ ...view, inMenu: true }))} />
        </div>
      </ProjectToolbar>
      <div className="project-version__files">
        {note && (
          <Notice tone="warning" className="project-version__note">
            <div role="alert">
              <p>{note.text}</p>
              <Button size="sm" variant="outline" onClick={undo.dismiss}>OK</Button>
            </div>
          </Notice>
        )}
        <FileDiffList
          summaryOverrides={rows}
          expansionCommand={expansion}
          initiallyOpenFirst
          renderActions={actions}
          renderPanel={({ path }) => <VersionFile projectId={projectId} versionId={version.id} path={path} layout={layout} showAll={whole.has(path)} onFoldable={folds => noteFoldable(path, folds)} />}
        />
        {hidden > 0 && <p className="project-finder__hint">{hidden} more files changed.</p>}
        {aside && <p className="project-finder__hint project-version__aside">{aside}</p>}
      </div>
    </section>
  )
}

function VersionFile({ projectId, versionId, path, layout, showAll, onFoldable }) {
  // A version never changes, so neither does what it did to a file.
  const diff = useQuery({
    queryKey: ['projects', 'version-diff', String(projectId), versionId, path],
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.versionDiff(projectId, versionId, path, { signal }), 'Change failed:'),
    staleTime: Infinity,
  })
  return <ProjectFileDiff query={diff} changed layout={layout} labels={null} showAll={showAll} onFoldable={onFoldable} />
}
