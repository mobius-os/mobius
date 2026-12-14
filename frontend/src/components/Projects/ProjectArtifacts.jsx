import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronRight, EditPencil as Pencil } from '@openai/apps-sdk-ui/components/Icon'
import RefreshCw from 'lucide-react/dist/esm/icons/refresh-cw.mjs'
import ScrollText from 'lucide-react/dist/esm/icons/scroll-text.mjs'
import Trash2 from 'lucide-react/dist/esm/icons/trash-2.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import {
  artifactStatusPill,
  artifactTypeName,
  isBuilding,
  normalizeArtifacts,
} from '../../lib/projectArtifacts.js'
import { dropBuildLogsOfBuilding, settleBuildLog } from '../../lib/projectArtifactViews.js'
import AppIcon from '../AppIcon.jsx'
import ApplyAppSourceButton from './ApplyAppSourceButton.jsx'
import ResultThumbnail from './ResultThumbnail.jsx'
import './Projects.css'
import { confirmDialog } from '../../lib/confirmDialog.js'

// The Artifacts zone: a project's buildable outputs. The project owns the
// source and the build; the artifact itself opens in its own independent
// viewer, so a card's main action is "open": its live thumbnail or its name.
// Its small, always-visible action set is jump-to-source, build/rebuild and
// delete, plus the build log when a build failed. Artifacts are created for
// you — a templated project comes with one predefined, and any file can be
// built into one from its menu in the finder — so there is no manual "new
// artifact" form here.
// One query for a project's results, shared by this list and the project
// sidebar's result rows.
export function projectArtifactsQuery(projectId) {
  return {
    queryKey: projectQueries.keys.artifacts(projectId),
    queryFn: async ({ signal }) => normalizeArtifacts(await jsonOrThrow(
      await api.projects.artifacts(projectId, { signal }),
      'Project artifacts failed:',
    )),
    // The owner shell forwards build-status events into this cache; a
    // collaborator route has no such stream, so poll only while a build runs.
    refetchInterval: query => (
      (query.state.data || []).some(row => row.status === 'building') ? 900 : false
    ),
  }
}

export default function ProjectArtifacts({ projectId, onOpen, onEditSource, canBuild = true, linkedApp, onOpenApp }) {
  const queryClient = useQueryClient()
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState('')
  // An open build log, by artifact id: { loading }, { text, truncated } or { error }.
  const [logs, setLogs] = useState({})
  const artifactsQuery = useQuery(projectArtifactsQuery(projectId))
  const artifacts = artifactsQuery.data || []

  // A build this view watched finish earns "PDF ready · Open" until the result
  // is opened or built again. Builds started by a save or an agent count too.
  // `watchingIds` holds what was building at the last commit, so the render
  // that first sees the finished build already says ready, with no "Built" flash.
  const [readyIds, setReadyIds] = useState(() => new Set())
  const [watchingIds, setWatchingIds] = useState(() => new Set())
  useEffect(() => {
    const rows = artifactsQuery.data || []
    const building = new Set(rows
      .filter(artifact => isBuilding(artifact) || busyId === artifact.id)
      .map(artifact => artifact.id))
    const finished = rows
      .filter(artifact => watchingIds.has(artifact.id) && !building.has(artifact.id) && artifact.status === 'ok')
      .map(artifact => artifact.id)
    if (!sameIds(watchingIds, building)) setWatchingIds(building)
    setLogs(current => dropBuildLogsOfBuilding(current, building))
    setReadyIds(current => {
      const next = new Set([...current].filter(id => !building.has(id)))
      for (const id of finished) next.add(id)
      return sameIds(current, next) ? current : next
    })
  }, [artifactsQuery.data, busyId, watchingIds])

  function openResult(artifactId) {
    setReadyIds(current => {
      if (!current.has(artifactId)) return current
      const next = new Set(current)
      next.delete(artifactId)
      return next
    })
    onOpen?.(artifactId)
  }

  async function build(artifact) {
    if (busyId || isBuilding(artifact)) return
    setBusyId(artifact.id); setError('')
    try {
      await jsonOrThrow(await api.projects.buildArtifact(projectId, artifact.id), 'Build failed:')
      await queryClient.invalidateQueries({ queryKey: projectQueries.keys.artifacts(projectId) })
    } catch (cause) {
      setError(cause?.message || 'Could not start the build.')
    } finally { setBusyId('') }
  }

  async function toggleLog(artifact) {
    if (logs[artifact.id]) { setLogs(({ [artifact.id]: _, ...rest }) => rest); return }
    setLogs(current => ({ ...current, [artifact.id]: { loading: true } }))
    try {
      const body = await jsonOrThrow(await api.projects.artifactLog(projectId, artifact.id), 'Build log failed:')
      setLogs(current => settleBuildLog(current, artifact.id, { text: body.log || '', truncated: !!body.truncated }))
    } catch (cause) {
      setLogs(current => settleBuildLog(current, artifact.id, { error: cause?.message || 'The build log could not be read.' }))
    }
  }

  // Removes the result and its built output; its source files stay.
  async function remove(artifact, name) {
    if (busyId || !(await confirmDialog({ title: `Delete the artifact “${name}”?`, message: 'Its built output and anything saved in it are removed. Its source files stay, so you can build it again.', confirmLabel: 'Delete', tone: 'danger' }))) return
    setBusyId(artifact.id); setError('')
    try {
      const response = await api.projects.deleteArtifact(projectId, artifact.id)
      if (!response.ok) await jsonOrThrow(response, 'Delete failed:')
      setLogs(({ [artifact.id]: _, ...rest }) => rest)
      await queryClient.invalidateQueries({ queryKey: projectQueries.keys.artifacts(projectId) })
    } catch (cause) {
      setError(cause?.message || 'Could not delete that artifact.')
    } finally { setBusyId('') }
  }

  return (
    <div className="project-artifacts">
      {error && <p className="projects-error" role="alert">{error}</p>}
      {linkedApp && <div className="project-artifacts__row project-artifacts__row--app">
        <button type="button" className="project-artifacts__main" aria-label={`Open running ${linkedApp.name}`} onClick={onOpenApp}>
          <AppIcon item={linkedApp} label={linkedApp.name} className="project-artifacts__app-icon" />
          <span className="project-artifacts__copy"><strong>{linkedApp.name}</strong></span>
          <span className="artifact-pill">Open app</span><ChevronRight width={16} height={16} aria-hidden="true" />
        </button>
        {canBuild && <div className="project-artifacts__build"><ApplyAppSourceButton projectId={projectId} app={linkedApp} onError={setError} className="project-artifacts__action" /></div>}
      </div>}
      {artifactsQuery.isLoading ? (
        <p className="projects-empty" role="status">Loading artifacts…</p>
      ) : artifactsQuery.isError ? (
        <div className="projects-empty" role="alert"><p>Artifacts are unavailable.</p><button type="button" onClick={() => artifactsQuery.refetch()}>Try again</button></div>
      ) : artifacts.length === 0 ? (
        !linkedApp && <p className="projects-empty project-artifacts__empty">Build a supported file from its actions, or ask a project chat to create something.</p>
      ) : (
        <div className="project-artifacts__list">
          {artifacts.map(artifact => {
            const building = isBuilding(artifact) || busyId === artifact.id
            const justBuilt = readyIds.has(artifact.id)
              || (watchingIds.has(artifact.id) && !building && artifact.status === 'ok')
            const pill = artifactStatusPill(artifact, { building, justBuilt })
            const name = artifact.name || artifact.id
            const typeName = artifactTypeName(artifact)
            const detail = [typeName === name ? '' : typeName, artifact.source].filter(Boolean).join(' · ')
            return (
              <div key={artifact.id} className="project-artifacts__card">
                <button type="button" className="project-artifacts__thumb" tabIndex={-1} aria-hidden="true" onClick={() => openResult(artifact.id)}>
                  <ResultThumbnail projectId={projectId} artifact={artifact} />
                </button>
                <div className="project-artifacts__meta">
                  <button type="button" className="project-artifacts__main" aria-label={`Open ${name}`} onClick={() => openResult(artifact.id)}>
                    <span className="project-artifacts__copy">
                      <strong>{name}</strong>
                      {detail && <small>{detail}</small>}
                    </span>
                    <span className={`artifact-pill artifact-pill--${pill.variant}`}>{pill.label}</span>
                  </button>
                  <div className="project-artifacts__tools">
                    {onEditSource && artifact.source && !artifact.source_missing && (
                      <button type="button" className="project-artifacts__action project-artifacts__action--text" aria-label={`Edit source of ${name}`} title="Edit source" onClick={() => onEditSource(artifact.source)}><Pencil width={15} height={15} aria-hidden="true" /><span>Edit</span></button>
                    )}
                    {canBuild && (() => {
                      const verb = artifact.has_output ? 'Rebuild' : 'Build'
                      return (
                        <button
                          type="button"
                          className="project-artifacts__action project-artifacts__action--text"
                          aria-label={`${verb} ${name}`}
                          title={verb}
                          disabled={building || artifact.source_missing}
                          onClick={() => void build(artifact)}
                        ><RefreshCw size={14} aria-hidden="true" className={building ? 'project-artifacts__action-icon--busy' : undefined} /><span>{building ? 'Building…' : verb}</span></button>
                      )
                    })()}
                    {(artifact.status === 'error' || logs[artifact.id]) && (
                      <button type="button" className="project-artifacts__action project-artifacts__action--text" aria-expanded={!!logs[artifact.id]} onClick={() => void toggleLog(artifact)}>
                        <ScrollText size={15} aria-hidden="true" /><span>{logs[artifact.id] ? 'Hide build log' : 'Build log'}</span>
                      </button>
                    )}
                    {canBuild && (
                      <button type="button" className="project-artifacts__action project-artifacts__action--danger" aria-label={`Delete ${name}`} title="Delete artifact" disabled={building} onClick={() => void remove(artifact, name)}>
                        <Trash2 size={15} aria-hidden="true" />
                      </button>
                    )}
                  </div>
                </div>
                {logs[artifact.id] && <BuildLog log={logs[artifact.id]} />}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

// The end of the last build's log, in the builder's own words.
function BuildLog({ log }) {
  return (
    <div className="project-artifacts__log" role="region" aria-label="Build log">
      {log.loading ? <p role="status">Reading the build log…</p>
        : log.error ? <p role="alert">{log.error}</p>
          : log.text ? <>{log.truncated && <p>Showing the end of a long log.</p>}<pre>{log.text}</pre></>
            : <p>This build left no log.</p>}
    </div>
  )
}

function sameIds(a, b) {
  return a.size === b.size && [...a].every(id => b.has(id))
}
