/* A private project's Changes: the versions Möbius saves by itself, each with
   who made it and Undo (ProjectVersionList, in the project's sidebar), and one
   of them opened as a tab, its files before and after (ProjectVersionView). */
import { Fragment, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import Redo2 from 'lucide-react/dist/esm/icons/redo-2.mjs'
import Undo2 from 'lucide-react/dist/esm/icons/undo-2.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import {
  clashText, fileCountLabel, listedVersions, projectHistoryKey, versionAuthor, versionDetail, versionTotals,
} from '../../lib/projectHistory.js'
import { formatRelativeTime } from '../../lib/relativeTime.js'
import Spinner from '../ui/Spinner.jsx'
import DiffLayoutSwitch, { useDiffLayout } from './DiffLayout.jsx'
import { ChangeLineCounts, ProjectFileDiff } from './ProjectChangeDiff.jsx'
import { entryIcon } from './ProjectFileTree.jsx'
import useNarrowerThan from './useNarrowerThan.js'
import './ProjectHistory.css'

// Two columns of code need this much room; narrower reads inline.
const SPLIT_WIDTH = 680
// Files whose changes are drawn at once; the rest follow on request.
const FILES_SHOWN = 10

const savedAt = version => new Date(version.at * 1000).toISOString()

/** Undo a version, or put an undone one back. `refused` says why the last one
 *  did not happen, beside the version it was about. */
export function useVersionUndo(projectId) {
  const queryClient = useQueryClient()
  const [busy, setBusy] = useState('')
  const [refused, setRefused] = useState(null) // { id, text }
  async function toggle(version) {
    if (busy) return true
    setBusy(version.id); setRefused(null)
    try {
      await jsonOrThrow(await api.projects.undoVersion(projectId, version.undone_by || version.id), 'Undo failed:')
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: projectHistoryKey(projectId) }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'files', projectId] }),
        queryClient.invalidateQueries({ queryKey: ['projects', 'git', projectId] }),
      ])
      return true
    } catch (cause) {
      setRefused({ id: version.id, text: cause?.code === 'changed_since' ? clashText(cause.detail || {}) : cause?.message || 'Could not undo this change.' })
      return false
    } finally { setBusy('') }
  }
  return { busy, refused, toggle, dismiss: () => setRefused(null) }
}

// `working` are the project's chats whose agent is at work now: their change
// is saved, and can be undone, once it is done.
export function ProjectVersionList({ history, working = [], activeId, showFiles, undo, onOpen }) {
  const versions = listedVersions(history.data?.pages)
  return (
    <div className="project-tree project-versions" role="group" aria-label="Changes">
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
              {!version.first && (
                <button
                  type="button"
                  className="project-change-diff__undo"
                  disabled={!!undo.busy}
                  aria-label={`${action} ${version.title}`}
                  title={action}
                  // What stands in the way is explained with the change itself.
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
      {history.isSuccess && versions.length === 0 && working.length === 0 && (
        <p className="project-finder__hint">What you and your agent change appears here by itself, and each change can be undone.</p>
      )}
      {history.hasNextPage && <button type="button" className="project-versions__more" disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>{history.isFetchingNextPage ? 'Loading…' : 'Show older changes'}</button>}
    </div>
  )
}

// `jump` ({ path, key }) scrolls to one of the version's files.
export function ProjectVersionView({ projectId, versionId, history, undo, jump, onOpenFile }) {
  const [node, setNode] = useState(null)
  const narrow = !!useNarrowerThan(node, SPLIT_WIDTH)
  const [layout, setLayout] = useDiffLayout(narrow)
  const [shown, setShown] = useState(FILES_SHOWN)
  const query = useQuery({
    queryKey: [...projectHistoryKey(projectId), 'version', versionId],
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.version(projectId, versionId, { signal }), 'Change failed:'),
    placeholderData: () => history.data?.pages.flatMap(page => page.versions).find(row => row.id === versionId),
    staleTime: 5_000,
  })
  const version = query.data
  const sections = useRef(new Map())
  useEffect(() => {
    const index = jump ? version?.files.findIndex(file => file.path === jump.path) ?? -1 : -1
    if (index < 0) return undefined
    setShown(count => Math.max(count, index + 1))
    const frame = requestAnimationFrame(() => sections.current.get(jump.path)?.scrollIntoView({ block: 'start' }))
    return () => cancelAnimationFrame(frame)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jump?.key, !!version])

  if (!version) {
    return <div ref={setNode} className="project-document__empty" role={query.isError ? 'alert' : 'status'}>
      {query.isError ? <><p>{query.error?.message || 'This change is unavailable.'}</p><button type="button" onClick={() => query.refetch()}>Try again</button></> : <p>Opening change…</p>}
    </div>
  }
  const undone = !!version.undone_by
  const Icon = undone ? Redo2 : Undo2
  const label = undone ? 'Put back' : 'Undo'
  const refused = undo.refused?.id === version.id ? undo.refused : null
  const hidden = version.file_count - Math.min(shown, version.files.length)
  return (
    <section ref={setNode} className={`project-version${undone ? ' project-version--undone' : ''}`} aria-label={version.title}>
      <header className="project-finder__pane-head">
        <div className="project-version__title">
          <strong>{version.title}</strong>
          <span>{undone ? 'Undone' : version.first ? '' : `${versionAuthor(version)} · `}{undone ? ' · ' : ''}{fileCountLabel(version.file_count)} · {formatRelativeTime(savedAt(version))}</span>
        </div>
        {!version.first && <ChangeLineCounts {...versionTotals(version)} />}
        <DiffLayoutSwitch layout={layout} onLayout={setLayout} iconOnly />
        {!version.first && (
          <div className="project-finder__pane-actions">
            <button type="button" disabled={!!undo.busy} onClick={() => void undo.toggle(version)}>
              {undo.busy === version.id ? <Spinner size={14} /> : <Icon size={14} aria-hidden="true" />} {label}
            </button>
          </div>
        )}
      </header>
      <div className="project-version__files">
        {refused && (
          <div className="project-version__refused" role="alert">
            <p>{refused.text}</p>
            <button type="button" onClick={undo.dismiss}>OK</button>
          </div>
        )}
        {version.files.slice(0, shown).map((file, index) => (
          <VersionFile
            key={file.path}
            projectId={projectId}
            version={version}
            file={file}
            layout={layout}
            labels={index === 0 ? ['Before', 'After'] : null}
            sectionRef={element => { if (element) sections.current.set(file.path, element); else sections.current.delete(file.path) }}
            onOpenFile={onOpenFile}
          />
        ))}
        {shown < version.files.length
          ? <button type="button" className="project-versions__more" onClick={() => setShown(count => count + FILES_SHOWN)}>Show more files ({hidden})</button>
          : hidden > 0 && <p className="project-finder__hint">{hidden} more files changed.</p>}
      </div>
    </section>
  )
}

const FILE_STATE = { added: 'New file', deleted: 'Deleted' }

function VersionFile({ projectId, version, file, layout, labels, sectionRef, onOpenFile }) {
  // A version never changes, so neither does what it did to a file.
  const diff = useQuery({
    queryKey: ['projects', 'version-diff', String(projectId), version.id, file.path],
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.versionDiff(projectId, version.id, file.path, { signal }), 'Change failed:'),
    staleTime: Infinity,
  })
  return (
    <section ref={sectionRef} className="project-version__file" aria-label={file.path}>
      <header>
        {file.status === 'deleted' ? <span className="project-version__path">{file.path}</span> : <button type="button" className="project-version__path" title={`Open ${file.path}`} onClick={() => onOpenFile(file.path)}>{file.path}</button>}
        {FILE_STATE[file.status] && !version.first && <span>{FILE_STATE[file.status]}</span>}
      </header>
      <ProjectFileDiff query={diff} changed layout={layout} labels={labels} />
    </section>
  )
}
