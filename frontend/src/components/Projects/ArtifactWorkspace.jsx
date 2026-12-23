import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { SettingsWrench as Hammer } from '@openai/apps-sdk-ui/components/Icon'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import Download from 'lucide-react/dist/esm/icons/download.mjs'
import ExternalLink from 'lucide-react/dist/esm/icons/external-link.mjs'
import HammerIcon from 'lucide-react/dist/esm/icons/hammer.mjs'
import Maximize from 'lucide-react/dist/esm/icons/maximize.mjs'
import Minimize from 'lucide-react/dist/esm/icons/minimize.mjs'
import Monitor from 'lucide-react/dist/esm/icons/monitor.mjs'
import RefreshCw from 'lucide-react/dist/esm/icons/refresh-cw.mjs'
import Smartphone from 'lucide-react/dist/esm/icons/smartphone.mjs'
import { api, BASE, jsonOrThrow } from '../../api/client.js'
import { projectQueries } from '../../hooks/queries.js'
import {
  artifactEntryPath,
  artifactPreviewKind,
  artifactStatus,
  artifactStatusPill,
  isBuilding,
  normalizeArtifacts,
} from '../../lib/projectArtifacts.js'
import { pinnedPreviewRevision } from '../../lib/projectArtifactViews.js'
import ProjectPdfPreview, { PdfPages, PdfZoom, pdfZoomActions, usePdfView } from './ProjectPdfPreview.jsx'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import { assembleProjectHtmlPreview } from '../../lib/projectPreview.js'
import ProjectToolbar, { ToolbarActions, ToolbarButton } from './ProjectToolbar.jsx'
import ProjectPreviewFrame from './ProjectPreviewFrame.jsx'
import { saveBlobAs } from '../../lib/saveFile.js'
import './Projects.css'
import './ArtifactViewerControls.css'

// The independent artifact viewer: the built result and nothing else. HTML
// renders in a sandboxed iframe with NO allow-same-origin (its JS can never
// read the parent token); PDFs render through pdfjs; images use a private
// object URL. The preview hot-swaps when a build finishes. Every control is in
// the one bar above the result (ProjectToolbar); where no tab names the result,
// the bar also starts with its name and the way back to the project. Full
// screen shows the result and that bar on the whole screen, so its pages can
// still be turned; Escape or the bar returns.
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
  const viewerRef = useRef(null)
  // A website's own view: how wide it is shown, and how often it was reloaded.
  const [width, setWidth] = useState('desktop')
  const [reload, setReload] = useState(0)
  const pdfView = usePdfView(typeof window !== 'undefined' && window.matchMedia?.('(max-width: 700px)').matches ? 'width' : 'page')
  // The PDF as it was fetched, for Download.
  const pdfBytesRef = useRef(null)
  const [fullscreen, setFullscreen] = useState(false)
  useEffect(() => {
    if (typeof document === 'undefined') return undefined
    const onChange = () => setFullscreen(!!viewerRef.current && document.fullscreenElement === viewerRef.current)
    document.addEventListener('fullscreenchange', onChange)
    return () => document.removeEventListener('fullscreenchange', onChange)
  }, [])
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

  const viewable = hasOutput && !!entryPath && ['html', 'pdf', 'image'].includes(preview)
  const website = viewable && preview === 'html'
  const building = busy || isBuilding(artifact)
  const pdf = viewable && preview === 'pdf'
  const actions = []
  if (pdf && pdfView.shown) {
    actions.push(...pdfZoomActions(pdfView).map(action => ({ ...action, inMenu: true })))
    actions.push({ id: 'download', label: 'Download', Icon: Download, disabled: !pdfView.pages, onClick: () => saveBlobAs(new Blob([pdfBytesRef.current], { type: 'application/pdf' }), entryPath.split('/').pop() || `${name}.pdf`) })
  }
  if (hasOutput && ['pdf', 'html'].includes(preview) && !readOnly) actions.push({ id: 'rebuild', label: building ? 'Building…' : 'Rebuild', Icon: HammerIcon, disabled: building, onClick: build })
  if (hasOutput && preview === 'html' && allowOpenInNewTab) actions.push({ id: 'tab', label: 'Open in new tab', Icon: ExternalLink, href: `${BASE}/shell/?${new URLSearchParams({ project: projectId, result: artifactId })}`, target: '_blank', rel: 'noopener noreferrer' })
  if (viewable && canFullscreen) actions.push(fullscreen
    ? { id: 'fullscreen', label: 'Exit full screen', Icon: Minimize, onClick: () => void document.exitFullscreen().catch(() => {}) }
    : { id: 'fullscreen', label: 'Full screen', Icon: Maximize, onClick: () => void viewerRef.current?.requestFullscreen?.().catch(() => {}) })

  return (
    <section ref={viewerRef} className="artifact-workspace" aria-label={`${name} artifact`}>
      <ProjectToolbar>
        {onOpenProject && <>
          <ToolbarButton label={projectName ? `Back to ${projectName}` : 'Back to project'} Icon={ArrowLeft} action onClick={onOpenProject} />
          <strong className="project-toolbar__title">{name}</strong>
        </>}
        {website && <div className="project-toolbar__group" role="group" aria-label="Preview width">
          <ToolbarButton label="Phone" aria-pressed={width === 'phone'} onClick={() => setWidth('phone')}><Smartphone size={14} aria-hidden="true" /><span className="project-toolbar__wide">Phone</span></ToolbarButton>
          <ToolbarButton label="Desktop" aria-pressed={width === 'desktop'} onClick={() => setWidth('desktop')}><Monitor size={14} aria-hidden="true" /><span className="project-toolbar__wide">Desktop</span></ToolbarButton>
        </div>}
        <span className={`artifact-pill artifact-pill--${pill.variant}${preview === 'pdf' && pill.variant === 'ok' ? ' project-toolbar__wide' : ''}`} role="status" title={pill.label}>{pill.label}</span>
        {pdf && <><PdfPages view={pdfView} /><PdfZoom view={pdfView} /></>}
        {(website || actions.length > 0) && <div className="project-toolbar__end" role="toolbar" aria-label="Artifact actions">
          {website && <ToolbarButton label="Reload" Icon={RefreshCw} onClick={() => setReload(value => value + 1)} />}
          <ToolbarActions actions={actions} />
        </div>}
      </ProjectToolbar>

      {error && <p className="projects-error" role="alert">{error}</p>}

      {hasOutput && status === 'error' && <p className="projects-error" role="status">The latest build failed. Showing the last successful artifact.</p>}
      <div className="artifact-workspace__surface">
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
          <ResultPreview projectId={projectId} artifact={artifact} version={previewVersion} width={width} reload={reload} pdfView={pdfView} pdfBytesRef={pdfBytesRef} />
        )}
      </div>
    </section>
  )
}

// A result's built output: a website, a PDF or an image. The viewer's bar holds
// its controls (`width` and `reload` for a website, `pdfView` for a PDF); a
// `thumbnail` shows only the page, takes no input, may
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

export function ResultPreview({ projectId, artifact, version, thumbnail = false, width = 'desktop', reload = 0, pdfView = null, pdfBytesRef = null }) {
  const artifactId = artifact.id
  const entryPath = artifactEntryPath(artifact)
  const name = artifact.name || artifactId
  const preview = artifactPreviewKind(artifact)
  if (!entryPath) return null
  if (preview === 'pdf') return <PdfPreview projectId={projectId} artifactId={artifactId} entryPath={entryPath} version={version} thumbnail={thumbnail} view={pdfView} bytesRef={pdfBytesRef} />
  if (preview === 'image') return <ImagePreview projectId={projectId} artifactId={artifactId} entryPath={entryPath} version={version} name={name} />
  if (preview === 'html') return <WebsitePreview projectId={projectId} artifactId={artifactId} sourcePath={artifact.source || entryPath} entryPath={entryPath} version={version} name={name} thumbnail={thumbnail} width={width} reload={reload} />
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
function WebsitePreview({ projectId, artifactId, sourcePath, entryPath, version, name, thumbnail, width, reload }) {
  const [doc, setDoc] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const entry = entryPath
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    setLoading(true); setError('')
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
        const assembled = await assembleProjectHtmlPreview(html, entry, loadText, loadDataUri)
        if (active) setDoc(assembled)
      } catch (cause) {
        if (active && cause?.name !== 'AbortError') setError(cause?.message || 'The artifact could not be loaded.')
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => { active = false; controller.abort() }
  }, [projectId, artifactId, entry, version, reload])

  if (error) return <div className="project-document__empty" role="alert"><h2>Couldn’t load this artifact</h2><p>{error}</p></div>
  if (loading && !doc) return <div className="project-document__empty" role="status"><p>Loading artifact…</p></div>
  return (
    <div className="artifact-viewer__website">
      <div className={`artifact-preview artifact-preview--${width}`}>
        <ProjectPreviewFrame
          key={`${artifactId}:${version}:${reload}`}
          projectId={projectId}
          sourcePath={sourcePath || entry}
          title={`${name} preview`}
          className="artifact-preview__frame"
          srcDoc={doc}
          allowFullscreen={!thumbnail}
          readOnlyStorage={thumbnail}
        />
      </div>
    </div>
  )
}

// The PDF preview: fetch compiled bytes through the authenticated output route
// (pdfjs cannot send the Bearer itself) and render via pdfjs.
// A superseded fetch is aborted; `version` re-fetches after a rebuild.
function PdfPreview({ projectId, artifactId, entryPath, version, thumbnail, view, bytesRef }) {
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
        if (!active) return
        if (bytesRef) bytesRef.current = bytes
        setData(bytes)
      } catch (cause) {
        if (active && cause?.name !== 'AbortError') setError(cause?.message || 'The document could not be loaded.')
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => { active = false; controller.abort() }
  }, [projectId, artifactId, entryPath, version, bytesRef])

  if (error) return <div className="project-document__empty" role="alert"><h2>Couldn’t load the document</h2><p>{error}</p></div>
  if (loading && !data) return <div className="project-document__empty" role="status"><p>Rendering document…</p></div>
  if (thumbnail) return <ProjectPdfPreview data={data} title="Artifact document" defaultFit="page" />
  return <ProjectPdfPreview data={data} title="Artifact document" view={view} />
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
