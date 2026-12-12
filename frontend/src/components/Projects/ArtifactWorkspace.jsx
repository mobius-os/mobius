import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ArrowLeft, SettingsWrench as Hammer } from '@openai/apps-sdk-ui/components/Icon'
import { api, BASE, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import {
  artifactEntryPath,
  artifactPreviewKind,
  artifactStatus,
  artifactStatusPill,
  artifactTypeName,
  isBuilding,
  normalizeArtifacts,
} from '../../lib/projectArtifacts.js'
import { pinnedPreviewRevision } from '../../lib/projectArtifactViews.js'
import ProjectPdfPreview from './ProjectPdfPreview.jsx'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import {
  assembleProjectHtmlPreview,
  copyPrivateSaves,
  dismissPrivateSavesOffer,
  privateSavesOffer,
} from '../../lib/projectPreview.js'
import { projectPreviewStorageKey } from '../../lib/projectPreviewStorage.js'
import ArtifactIdentityIcon from './ArtifactIdentityIcon.jsx'
import ProjectPreviewFrame from './ProjectPreviewFrame.jsx'
import { saveBlobAs } from '../../lib/saveFile.js'
import './Projects.css'
import './ArtifactViewerControls.css'

// The independent artifact viewer: the built result and nothing else. HTML
// renders in a sandboxed iframe with NO allow-same-origin (its JS can never
// read the parent token); PDFs render through pdfjs; images use a private
// object URL. The preview hot-swaps when a build finishes, and the viewer
// offers a back bar whenever its host provides project navigation. Full screen
// shows the result alone on the whole screen; Escape returns.
export default function ArtifactWorkspace({ projectId, project, onOpenApp, artifactId, projectName, onOpenProject, readOnly = false, allowOpenInNewTab = false }) {
  const artifactsQuery = useQuery({
    queryKey: projectQueries.keys.artifacts(projectId),
    queryFn: async ({ signal }) => normalizeArtifacts(await jsonOrThrow(
      await api.projects.artifacts(projectId, { signal }),
      'Project artifacts failed:',
    )),
    // The owner shell also forwards build-status events, but an invited
    // collaborator runs in an isolated route without that stream. Poll only
    // while this exact artifact is building so both surfaces hot-swap reliably.
    refetchInterval: query => {
      const current = (query.state.data || []).find(
        row => String(row.id) === String(artifactId),
      )
      return current?.status === 'building' ? 900 : false
    },
  })
  const artifact = useMemo(
    () => (artifactsQuery.data || []).find(row => String(row.id) === String(artifactId)) || null,
    [artifactsQuery.data, artifactId],
  )
  const status = artifactStatus(artifact)
  const preview = artifactPreviewKind(artifact)
  const hasOutput = !!artifact?.has_output

  const [busy, setBusy] = useState(false)
  const pill = artifactStatusPill(artifact, { building: busy })
  const [error, setError] = useState('')
  const surfaceRef = useRef(null)
  const [canFullscreen] = useState(() => typeof document !== 'undefined' && !!document.fullscreenEnabled)
  const previewVersion = usePinnedPreviewRevision(artifact)

  async function build() {
    if (busy || isBuilding(artifact)) return
    setBusy(true); setError('')
    try {
      await jsonOrThrow(await api.projects.buildArtifact(projectId, artifactId), 'Build failed:')
      await artifactsQuery.refetch()
    } catch (cause) {
      setError(cause?.message || 'Could not start the build.')
    } finally { setBusy(false) }
  }

  const entryPath = artifact ? artifactEntryPath(artifact) : null
  const name = artifact?.name || artifactId

  if (!artifactsQuery.isLoading && !artifact && linkedProjectAppId(project) && project.template?.retired_app_previews?.includes(artifactId)) {
    return <section className="artifact-workspace"><div className="projects-empty">
      <p>This Project now opens the installed app, not a separate preview.</p>
      {onOpenApp && <button type="button" onClick={() => onOpenApp(linkedProjectAppId(project))}>Open app</button>}
      {onOpenProject && <button type="button" onClick={onOpenProject}>Back to project</button>}
    </div></section>
  }
  if (artifactsQuery.isLoading) {
    return <section className="artifact-workspace" aria-busy="true"><p className="projects-empty" role="status">Loading artifact…</p></section>
  }
  if (!artifact) {
    return (
      <section className="artifact-workspace">
        <div className="projects-empty" role="alert">
          <p>This artifact is no longer available.</p>
          {onOpenProject && <button type="button" onClick={onOpenProject}>Back to project</button>}
        </div>
      </section>
    )
  }

  // Rebuild, Open in new tab and Full screen sit beside the status in the
  // header; a surface without a header shows them as their own strip.
  const viewable = hasOutput && !!entryPath && ['html', 'pdf', 'image'].includes(preview)
  const rebuild = hasOutput && ['pdf', 'html'].includes(preview) && !readOnly
  const openInNewTab = hasOutput && preview === 'html' && allowOpenInNewTab
  const fullscreen = viewable && canFullscreen
  const resultActions = (rebuild || openInNewTab || fullscreen) && (
    <div className="artifact-viewer__actions" role="toolbar" aria-label="Artifact actions">
      {rebuild && <button type="button" disabled={busy || isBuilding(artifact)} onClick={build}>{busy || isBuilding(artifact) ? 'Building…' : 'Rebuild'}</button>}
      {openInNewTab && <a href={`${BASE}/shell/?${new URLSearchParams({ project: projectId, result: artifactId })}`} target="_blank" rel="noopener noreferrer">Open in new tab</a>}
      {fullscreen && <button type="button" onClick={() => void surfaceRef.current?.requestFullscreen?.().catch(() => {})}>Full screen</button>}
    </div>
  )

  return (
    <section className="artifact-workspace" aria-label={`${name} artifact`}>
      {onOpenProject && <header className="artifact-workspace__header">
        <button type="button" className="project-icon-button" aria-label="Back to project" title={projectName ? `Back to ${projectName}` : 'Back to project'} onClick={onOpenProject}><ArrowLeft width={18} height={18} /></button>
        <ArtifactIdentityIcon artifact={artifact} size={34} />
        <div className="artifact-workspace__identity">
          <strong>{name}</strong>
          <small>{artifactTypeName(artifact)}</small>
        </div>
        <span className={`artifact-pill artifact-pill--${pill.variant}`} role="status">{pill.label}</span>
        {resultActions}
      </header>}

      {error && <p className="projects-error" role="alert">{error}</p>}

      {hasOutput && status === 'error' && <p className="projects-error" role="status">The latest build failed. Showing the last successful artifact.</p>}
      {!onOpenProject && (
        <div className="artifact-workspace__bar">
          <ArtifactIdentityIcon artifact={artifact} size={20} />
          <strong className="artifact-workspace__bar-name">{name}</strong>
          <span className={`artifact-pill artifact-pill--${pill.variant}`} role="status">{pill.label}</span>
          {resultActions}
        </div>
      )}
      <div className="artifact-workspace__surface" ref={surfaceRef}>
        {!hasOutput ? (
          <div className="project-document__empty" role="status">
            <Hammer width={42} height={42} aria-hidden="true" />
            <h2>{status === 'building' ? 'Building your artifact…' : 'Nothing built yet'}</h2>
            <p>{status === 'building' ? 'The preview will appear here when it is ready.' : status === 'error' ? 'The last build failed. Fix the source and build again.' : 'Build this artifact to see it here.'}</p>
            {!readOnly && <button type="button" className="project-build-button" disabled={busy || status === 'building'} onClick={build}><Hammer width={16} height={16} aria-hidden="true" /><span>Build</span></button>}
          </div>
        ) : !viewable ? (
          <div className="project-document__empty" role="alert"><h2>Artifact declaration unavailable</h2><p>This Project does not declare how to open its built output.</p></div>
        ) : (
          <ResultPreview projectId={projectId} artifact={artifact} version={previewVersion} saves={!readOnly} />
        )}
      </div>
    </section>
  )
}

// A result's built output: a website, a PDF or an image. The viewer shows it
// with its controls; a `thumbnail` shows only the page, takes no input, may
// not go full screen and never stores what its page writes.
// The output revision a preview shows: the last successful build, kept
// mounted while its replacement builds or after a failed build. The next
// durable completion revision replaces it even if the transient building
// state was coalesced out of the query stream.
export function usePinnedPreviewRevision(artifact) {
  const shownRef = useRef('')
  shownRef.current = pinnedPreviewRevision(shownRef.current, artifact)
  return shownRef.current
}

// `saves`: a result's own tab for someone who may edit the project keeps its
// saved data (a game's progress) with the project on the server.
export function ResultPreview({ projectId, artifact, version, thumbnail = false, saves = false }) {
  const artifactId = artifact.id
  const entryPath = artifactEntryPath(artifact)
  const name = artifact.name || artifactId
  const preview = artifactPreviewKind(artifact)
  if (!entryPath) return null
  if (preview === 'pdf') return <PdfPreview projectId={projectId} artifactId={artifactId} entryPath={entryPath} version={version} name={name} thumbnail={thumbnail} />
  if (preview === 'image') return <ImagePreview projectId={projectId} artifactId={artifactId} entryPath={entryPath} version={version} name={name} />
  if (preview === 'html') return <WebsitePreview projectId={projectId} artifactId={artifactId} sourcePath={artifact.source || entryPath} entryPath={entryPath} version={version} name={name} thumbnail={thumbnail} saves={saves && !thumbnail} />
  return null
}

// The static-site preview. The shell fetches the built output over the
// authenticated route (Bearer) and inlines the entry's local CSS/JS into a
// self-contained srcDoc on an opaque origin — never a token-bearing src URL a
// sandboxed artifact could read from window.location. The frame is sandboxed
// allow-scripts WITHOUT allow-same-origin (real sites run; their JS cannot reach
// the owner token). Uninlined/remote refs are CSP-blocked so a missing local
// dependency stays visible rather than silently loading. A superseded fetch is
// aborted; `version` re-assembles after a rebuild (the hot-swap).
// `saves` keeps the page's data with the project (see ResultPreview). When the
// shared saves cannot load, the page does not start on this browser's private
// saves behind the person's back: they retry, or choose to play with saves
// kept on this device only.
// A frame runs only on the view loaded for exactly what it shows now: its
// document, its store and its identity are committed together once they are
// ready. A reload, a rebuild, a copy or a change of where saves are kept takes
// the frame down until its replacement has loaded, so no page keeps writing
// from a snapshot that is no longer the one it would start from.
export function WebsitePreview({ projectId, artifactId, sourcePath, entryPath, version, name, thumbnail, saves }) {
  const [view, setView] = useState(null)
  const [error, setError] = useState('')
  const [savesError, setSavesError] = useState('')
  const [deviceOnly, setDeviceOnly] = useState(false)
  const [offer, setOffer] = useState(null)
  const [copying, setCopying] = useState(false)
  const [offerError, setOfferError] = useState('')
  const [copied, setCopied] = useState(0)
  const [reload, setReload] = useState(0)
  const [width, setWidth] = useState('desktop')
  const entry = entryPath
  const shared = saves && !deviceOnly
  const storageKey = projectPreviewStorageKey(projectId, sourcePath || entry)
  const request = previewRequest({ projectId, artifactId, entry, version, reload, shared, storageKey })
  const current = view?.request === request ? view : null
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    setError(''); setSavesError('')
    ;(async () => {
      try {
        const res = await api.projects.artifactOutput(projectId, artifactId, entry, { signal: controller.signal })
        if (!active) return
        if (!res.ok) throw new Error(`The artifact could not be loaded (${res.status}).`)
        const html = await res.text()
        const loadText = async (path) => {
          const dep = await api.projects.artifactOutput(projectId, artifactId, path, { signal: controller.signal })
          if (!dep.ok) throw new Error(`dependency ${path} failed (${dep.status})`)
          return dep.text()
        }
        // Local images/fonts/backgrounds become data: URIs so the site renders
        // fully inside the opaque sandboxed srcDoc (relative URLs are CSP-blocked).
        const loadDataUri = async (path) => {
          const dep = await api.projects.artifactOutput(projectId, artifactId, path, { signal: controller.signal })
          if (!dep.ok) throw new Error(`asset ${path} failed (${dep.status})`)
          const blob = await dep.blob()
          return await new Promise((resolve, reject) => {
            const reader = new FileReader()
            reader.onload = () => resolve(reader.result)
            reader.onerror = () => reject(reader.error)
            reader.readAsDataURL(blob)
          })
        }
        let store = null
        if (shared) {
          try {
            store = await loadResultSaves(projectId, artifactId, controller.signal)
          } catch (cause) {
            if (cause?.name === 'AbortError') throw cause
            if (active) {
              setOffer(null)
              setSavesError(cause?.message || 'The shared saves could not load.')
            }
            return
          }
        }
        if (!active) return
        const doc = await assembleProjectHtmlPreview(html, entry, loadText, loadDataUri, 'personal', store?.values)
        if (active) {
          setView({ request, doc, store })
          setOffer(store ? privateSavesOffer(browserStorage(), storageKey) : null)
        }
      } catch (cause) {
        if (active && cause?.name !== 'AbortError') setError(cause?.message || 'The artifact could not be loaded.')
      }
    })()
    return () => { active = false; controller.abort() }
  }, [projectId, artifactId, entry, version, reload, shared, storageKey, request])

  // One request keeps all the copies or none. Either way the page restarts on
  // a fresh read of the shared saves; until then it is not running, so it
  // cannot save over what was just copied.
  const copyOffer = async () => {
    if (!current?.store || !offer) return
    setCopying(true); setOfferError(''); setCopied(0)
    try {
      const count = await copyPrivateSaves(browserStorage(), storageKey, current.store.copy)
      dismissPrivateSavesOffer(browserStorage(), storageKey, offer.signature)
      setOffer(null)
      setCopied(count)
    } catch (cause) {
      setOfferError(`Nothing was copied. ${cause?.message || 'The saves could not be copied.'}`)
    } finally {
      setCopying(false)
      setReload(value => value + 1)
    }
  }
  const dismissOffer = () => {
    dismissPrivateSavesOffer(browserStorage(), storageKey, offer.signature)
    setOffer(null); setOfferError('')
  }

  if (error) return <div className="project-document__empty" role="alert"><h2>Couldn’t load this artifact</h2><p>{error}</p></div>
  if (savesError) return <SharedSavesUnavailable message={savesError}
    onRetry={() => setReload(value => value + 1)} onPlayOnDevice={() => setDeviceOnly(true)} />
  if (!current || copying) return <div className="project-document__empty" role="status"><p>{copying ? 'Copying saves to the project…' : 'Loading artifact…'}</p></div>
  const store = current.store
  const replaced = offer && store ? offer.paths.filter(path => Object.hasOwn(store.values, path)).length : 0
  return (
    <div className="artifact-viewer__website">
      {!thumbnail && <div className="artifact-viewer__actions" role="toolbar" aria-label="Website preview controls">
        <button type="button" onClick={() => setReload(value => value + 1)}>Reload</button>
        <button type="button" aria-pressed={width === 'phone'} onClick={() => setWidth('phone')}>Phone</button>
        <button type="button" aria-pressed={width === 'desktop'} onClick={() => setWidth('desktop')}>Desktop</button>
        {saves && !store && <>
          <span className="artifact-saves__device-note">Saves stay on this device only</span>
          <button type="button" onClick={() => setDeviceOnly(false)}>Use shared saves</button>
        </>}
      </div>}
      {offer && store && <PrivateSavesOffer count={offer.paths.length} replaced={replaced}
        copying={copying} error={offerError} onCopy={copyOffer} onDismiss={dismissOffer} />}
      {!offer && store && copied > 0 && <p className="artifact-saves__copied" role="status">
        {copied === 1 ? 'Copied 1 save to the project.' : `Copied ${copied} saves to the project.`}
      </p>}
      <div className={`artifact-preview artifact-preview--${width}`}>
        <ProjectPreviewFrame
          key={current.request}
          projectId={projectId}
          sourcePath={sourcePath || entry}
          title={`${name} preview`}
          className="artifact-preview__frame"
          srcDoc={current.doc}
          allowFullscreen={!thumbnail}
          readOnlyStorage={thumbnail}
          savedStore={store}
        />
      </div>
    </div>
  )
}

// What a preview frame is loaded for. A view committed for any other request
// is stale and is never shown.
function previewRequest({ projectId, artifactId, entry, version, reload, shared, storageKey }) {
  return JSON.stringify([projectId, artifactId, entry, version, reload, shared ? 'shared' : 'device', storageKey])
}

export function SharedSavesUnavailable({ message, onRetry, onPlayOnDevice }) {
  return (
    <div className="project-document__empty" role="alert">
      <h2>Couldn’t load the shared saves</h2>
      <p>{message}</p>
      <p>This result keeps its saves with the project. Try again, or play with saves kept on this device only; they won’t be shared or reach the project.</p>
      <div className="artifact-saves__choices">
        <button type="button" onClick={onRetry}>Retry</button>
        <button type="button" onClick={onPlayOnDevice}>Play with saves on this device only</button>
      </div>
    </div>
  )
}

export function PrivateSavesOffer({ count, replaced, copying, error, onCopy, onDismiss }) {
  return (
    <div className="artifact-saves__offer" role="region" aria-label="Saves from this browser">
      <p>
        {count === 1 ? 'A save from this browser isn’t shared.' : `${count} saves from this browser aren’t shared.`}
        {' '}Copy {count === 1 ? 'it' : 'them'} to the project?
        {replaced > 0 && ` This replaces ${replaced === 1 ? 'a shared save' : `${replaced} shared saves`} with the same name.`}
      </p>
      {error && <p role="alert">{error}</p>}
      <button type="button" onClick={onCopy} disabled={copying}>{copying ? 'Copying…' : 'Copy to project'}</button>
      <button type="button" onClick={onDismiss} disabled={copying}>Dismiss</button>
    </div>
  )
}

function browserStorage() {
  try {
    return globalThis.localStorage ?? null
  } catch {
    return null
  }
}

// The PDF preview: fetch compiled bytes through the authenticated output route
// (pdfjs cannot send the Bearer itself) and render via pdfjs.
// A superseded fetch is aborted; `version` re-fetches after a rebuild.
function PdfPreview({ projectId, artifactId, entryPath, version, name, thumbnail }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    setLoading(true); setError('')
    ;(async () => {
      try {
        const res = await api.projects.artifactOutput(projectId, artifactId, entryPath, { signal: controller.signal })
        if (!active) return
        if (!res.ok) throw new Error(`The document could not be loaded (${res.status}).`)
        const bytes = new Uint8Array(await res.arrayBuffer())
        if (active) setData(bytes)
      } catch (cause) {
        if (active && cause?.name !== 'AbortError') setError(cause?.message || 'The document could not be loaded.')
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => { active = false; controller.abort() }
  }, [projectId, artifactId, entryPath, version])

  if (error) return <div className="project-document__empty" role="alert"><h2>Couldn’t load the document</h2><p>{error}</p></div>
  if (loading && !data) return <div className="project-document__empty" role="status"><p>Rendering document…</p></div>
  if (thumbnail) return <ProjectPdfPreview data={data} title="Artifact document" defaultFit="page" />
  const defaultFit = typeof window !== 'undefined' && window.matchMedia?.('(max-width: 700px)').matches ? 'width' : 'page'
  return <ProjectPdfPreview data={data} title="Artifact document" defaultFit={defaultFit} controls
    onDownload={() => saveBlobAs(new Blob([data], { type: 'application/pdf' }), entryPath.split('/').pop() || `${name}.pdf`)} />
}

function ImagePreview({ projectId, artifactId, entryPath, version, name }) {
  const [src, setSrc] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const srcRef = useRef('')
  useEffect(() => () => {
    if (srcRef.current) URL.revokeObjectURL(srcRef.current)
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    setLoading(true); setError('')
    ;(async () => {
      try {
        const res = await api.projects.artifactOutput(
          projectId, artifactId, entryPath || 'preview.png',
          { signal: controller.signal },
        )
        if (!res.ok) throw new Error(`The image could not be loaded (${res.status}).`)
        const objectUrl = URL.createObjectURL(await res.blob())
        if (active) {
          const previous = srcRef.current
          srcRef.current = objectUrl
          setSrc(objectUrl)
          if (previous) URL.revokeObjectURL(previous)
        } else {
          URL.revokeObjectURL(objectUrl)
        }
      } catch (cause) {
        if (active && cause?.name !== 'AbortError') {
          setError(cause?.message || 'The image could not be loaded.')
        }
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => {
      active = false
      controller.abort()
    }
  }, [projectId, artifactId, entryPath, version])

  if (error) return <div className="project-document__empty" role="alert"><h2>Couldn’t load the image</h2><p>{error}</p></div>
  if (loading && !src) return <div className="project-document__empty" role="status"><p>Loading image…</p></div>
  return <div className="artifact-preview artifact-preview--image"><img src={src} alt={`${name} preview`} /></div>
}

// A result's server-side saves. A read that fails rejects (the tab then asks
// before playing without them), and so does every refused save, removal or
// copy.
export async function loadResultSaves(projectId, artifactId, signal) {
  const failure = async (response, fallback) => {
    let detail = ''
    try { detail = (await response.json())?.detail || '' } catch { /* not JSON */ }
    return new Error(typeof detail === 'string' && detail ? detail : `${fallback} (${response.status}).`)
  }
  let res
  try {
    res = await api.projects.artifactData(projectId, artifactId, { signal })
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    throw new Error('The shared saves could not be reached.')
  }
  if (!res.ok) throw await failure(res, 'The shared saves could not load')
  const body = await res.json().catch(() => null)
  if (!body?.values || typeof body.values !== 'object' || Array.isArray(body.values)) {
    throw new Error('The shared saves could not be read.')
  }
  const write = async response => {
    if (!response.ok) throw await failure(response, 'Saving failed')
  }
  return {
    values: body.values,
    save: async (path, value) => write(await api.projects.putArtifactData(projectId, artifactId, path, value)),
    remove: async path => write(await api.projects.deleteArtifactData(projectId, artifactId, path)),
    // Several saves at once, all kept or none (copying this browser's saves).
    copy: async values => write(await api.projects.copyArtifactData(projectId, artifactId, values)),
  }
}
