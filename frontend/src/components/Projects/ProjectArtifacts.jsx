import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronRight, EditPencil as Pencil } from '@openai/apps-sdk-ui/components/Icon'
import Ellipsis from 'lucide-react/dist/esm/icons/ellipsis.mjs'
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
  resultQualifiers,
} from '../../lib/projectArtifacts.js'
import { dropBuildLogsOfBuilding, settleBuildLog } from '../../lib/projectArtifactViews.js'
import AppIcon from '../AppIcon.jsx'
import ApplyAppSourceButton from './ApplyAppSourceButton.jsx'
import ArtifactIdentityIcon from './ArtifactIdentityIcon.jsx'
import ResultThumbnail from './ResultThumbnail.jsx'
import useMenuKeys from './useMenuKeys.js'
import usePopoverDismiss from './usePopoverDismiss.js'
import '../SettingsView/SettingsPage.css'
import './Projects.css'
import { confirmDialog } from '../../lib/confirmDialog.js'

// The Artifacts zone: a project's buildable outputs. The project owns the
// source and the build; the artifact itself opens in its own independent
// viewer, so a card's main action is "open": its live thumbnail or its name.
// Its small, always-visible action set is jump-to-source, build/rebuild and
// delete, plus the build log when a build failed. On a phone (`compact`) each
// card is one row, with those actions in a menu. Artifacts are created for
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

export default function ProjectArtifacts({ projectId, template, onOpen, onEditSource, canBuild = true, linkedApp, onOpenApp, compact = false }) {
  const queryClient = useQueryClient()
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState('')
  // An open build log, by artifact id: { loading }, { text, truncated } or { error }.
  const [logs, setLogs] = useState({})
  const artifactsQuery = useQuery(projectArtifactsQuery(projectId))
  const artifacts = artifactsQuery.data || []
  const qualifiers = resultQualifiers(artifacts)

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
  async function remove(artifact, called) {
    if (busyId || !(await confirmDialog({ title: `Delete the artifact ${called}?`, message: 'Its built output and anything saved in it are removed. Its source files stay, so you can build it again.', confirmLabel: 'Delete', tone: 'danger' }))) return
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
          <span className="project-artifacts__copy"><strong className="settings-item__title">{linkedApp.name}</strong></span>
          <span className="artifact-pill">Open app</span><ChevronRight width={16} height={16} aria-hidden="true" />
        </button>
        {canBuild && <div className="project-artifacts__build"><ApplyAppSourceButton projectId={projectId} app={linkedApp} onError={setError} className="project-artifacts__action" /></div>}
      </div>}
      {artifactsQuery.isLoading ? (
        <p className="projects-empty" role="status">Loading artifacts…</p>
      ) : artifactsQuery.isError ? (
        <div className="projects-empty" role="alert"><p>Artifacts are unavailable.</p><button type="button" onClick={() => artifactsQuery.refetch()}>Try again</button></div>
      ) : artifacts.length === 0 ? (
        !linkedApp && <p className="projects-empty project-artifacts__empty">What you make in this project shows up here. Ask a chat for something, like a web page or a PDF.</p>
      ) : (
        <div className={`project-artifacts__list${compact ? ' project-artifacts__list--rows' : ''}`}>
          {artifacts.map(artifact => {
            const building = isBuilding(artifact) || busyId === artifact.id
            const justBuilt = readyIds.has(artifact.id)
              || (watchingIds.has(artifact.id) && !building && artifact.status === 'ok')
            const pill = artifactStatusPill(artifact, { building, justBuilt })
            const name = artifact.name || artifact.id
            // Everything that acts on a result says which one, where a name is shared.
            const qualifier = qualifiers.get(artifact.id)
            const fullName = qualifier ? `${name} (${qualifier})` : name
            const typeName = artifactTypeName(artifact)
            const detail = [typeName === name ? '' : typeName, artifact.source].filter(Boolean).join(' · ')
            const verb = artifact.has_output ? 'Rebuild' : 'Build'
            const actions = [
              onEditSource && artifact.source && !artifact.source_missing && { id: 'edit', label: 'Edit source', text: 'Edit', name: `Edit source of ${fullName}`, Icon: Pencil, onClick: () => onEditSource(artifact.source) },
              canBuild && { id: 'build', label: building ? 'Building…' : verb, name: `${verb} ${fullName}`, Icon: RefreshCw, busy: building, disabled: building || artifact.source_missing, onClick: () => void build(artifact) },
              (artifact.status === 'error' || logs[artifact.id]) && { id: 'log', label: logs[artifact.id] ? 'Hide build log' : 'Build log', name: qualifier && `Build log of ${fullName}`, Icon: ScrollText, expanded: !!logs[artifact.id], onClick: () => void toggleLog(artifact) },
              canBuild && { id: 'delete', label: 'Delete', text: '', name: `Delete ${fullName}`, Icon: Trash2, danger: true, disabled: building, onClick: () => void remove(artifact, `“${name}”${qualifier ? ` (${qualifier})` : ''}`) },
            ].filter(Boolean)
            // A phone reads the list as rows: what it is, its state, and one
            // menu for what can be done with it.
            if (compact) return (
              <div key={artifact.id} className="project-artifacts__card project-artifacts__card--row">
                <div className="project-artifacts__meta">
                  <button type="button" className="project-artifacts__main" aria-label={`Open ${fullName}`} onClick={() => openResult(artifact.id)}>
                    <ArtifactIdentityIcon artifact={artifact} template={template} size={40} />
                    <span className="project-artifacts__copy">
                      <strong className="settings-item__title">{name}</strong>
                      {qualifier && <small className="settings-item__sub project-artifacts__qualifier">{qualifier}</small>}
                      <small className="settings-item__sub">{typeName !== name && pill.variant !== 'ready' && `${typeName} · `}<span className={`project-artifacts__state--${pill.variant}`}>{pill.label}</span></small>
                    </span>
                  </button>
                  {actions.length > 0 && <ArtifactMenu name={fullName} qualifier={qualifier} actions={actions} />}
                </div>
                {logs[artifact.id] && <BuildLog log={logs[artifact.id]} />}
              </div>
            )
            return (
              <div key={artifact.id} className="project-artifacts__card">
                <button type="button" className="project-artifacts__thumb" tabIndex={-1} aria-hidden="true" onClick={() => openResult(artifact.id)}>
                  <ResultThumbnail projectId={projectId} artifact={artifact} template={template} />
                </button>
                <div className="project-artifacts__meta">
                  <button type="button" className="project-artifacts__main" aria-label={`Open ${fullName}`} onClick={() => openResult(artifact.id)}>
                    <span className="project-artifacts__copy">
                      <strong className="settings-item__title">{name}</strong>
                      {detail && <small className="settings-item__sub">{detail}</small>}
                    </span>
                    <span className={`artifact-pill artifact-pill--${pill.variant}`}>{pill.label}</span>
                  </button>
                  <div className="project-artifacts__tools">
                    {actions.map(({ id, label, text = label, name: actionName, Icon, busy, danger, disabled, expanded, onClick }) => (
                      <button
                        key={id}
                        type="button"
                        className={`project-artifacts__action${danger ? ' project-artifacts__action--danger' : ' project-artifacts__action--text'}`}
                        aria-label={actionName}
                        aria-expanded={expanded}
                        title={actionName && label}
                        disabled={disabled}
                        onClick={onClick}
                      ><Icon width={15} height={15} aria-hidden="true" className={busy ? 'project-artifacts__action-icon--busy' : undefined} />{text && <span>{text}</span>}</button>
                    ))}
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

// Between a menu and its button, and between it and the edge of the list.
const MENU_GAP = 6

function scrollArea(node) {
  for (let area = node.parentElement; area; area = area.parentElement) {
    if (/auto|scroll/.test(getComputedStyle(area).overflowY)) return area
  }
  return document.documentElement
}

// A phone row's one menu: the same actions a card shows as buttons.
function ArtifactMenu({ name, qualifier, actions }) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef(null)
  const close = useCallback(() => setOpen(false), [])
  usePopoverDismiss(open, rootRef, close)
  const { menuRef, onKeyDown } = useMenuKeys(open, close)
  // Below its button, or above it where the list's visible part has more room
  // there; never taller than that room. Scrolling the list would carry it out
  // of view, so that closes it.
  useLayoutEffect(() => {
    if (!open) return undefined
    const menu = menuRef.current
    const list = scrollArea(rootRef.current)
    const area = list.getBoundingClientRect()
    const button = rootRef.current.getBoundingClientRect()
    const below = area.bottom - button.bottom - MENU_GAP
    const above = button.top - area.top - MENU_GAP
    const up = menu.offsetHeight > below && above > below
    menu.classList.toggle('project-artifacts__menu-list--up', up)
    menu.style.maxHeight = `${up ? above : below}px`
    // A scroll from before it opened may only be told of now.
    const from = list.scrollTop
    const onScroll = () => { if (list.scrollTop !== from) close() }
    list.addEventListener('scroll', onScroll, { passive: true })
    return () => list.removeEventListener('scroll', onScroll)
  }, [open, close, menuRef])
  return (
    <div className="project-artifacts__menu" ref={rootRef}>
      <button type="button" className="project-artifacts__action" aria-label={`Actions for ${name}`} aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(value => !value)}><Ellipsis size={18} aria-hidden="true" /></button>
      {open && (
        <div ref={menuRef} className="m-menu" role="menu" aria-label={`Actions for ${name}`} onKeyDown={onKeyDown}>
          {actions.map(({ id, label, Icon, danger, disabled, onClick }) => (
            <button key={id} type="button" className={`m-menu__row${danger ? ' project-menu__danger' : ''}`} role="menuitem" aria-label={qualifier && `${label} (${qualifier})`} disabled={disabled} onClick={() => { close(); onClick() }}>
              <Icon width={16} height={16} aria-hidden="true" /> {label}
            </button>
          ))}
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
