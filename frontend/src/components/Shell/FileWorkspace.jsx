/* A read-only workspace view of the original file, using the owner filesystem reader. */
import { useEffect, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { saveBlobAs } from '../../lib/saveFile.js'
import { workspaceFileName } from '../../lib/workspaceFile.js'
import ProjectPdfPreview, { PdfPages, PdfZoom, pdfZoomActions, usePdfView } from '../Projects/ProjectPdfPreview.jsx'
import ProjectToolbar, { ToolbarActions } from '../Projects/ProjectToolbar.jsx'
import '../Projects/Projects.css'
import './FileWorkspace.css'

const RASTER_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif', 'image/bmp'])
const TOO_LARGE = 'This file is too large to open here. Ask the agent to work with it instead.'

async function readFileResponse(url, signal) {
  const response = await apiFetch(url, { signal, timeoutMs: 20000, cache: 'no-store' })
  if (response.ok) return response
  if (response.status === 401 || response.status === 403) throw new Error('You don’t have access to this file.')
  if (response.status === 404) throw new Error('This file no longer exists or has moved.')
  if (response.status === 413) throw new Error(TOO_LARGE)
  throw new Error('Couldn’t open this file.')
}

async function fileReaderUrl(path, signal) {
  // The reader takes a path relative to its configured root, not /data.
  // Check that boundary before reading so a different root cannot open a
  // same-named file by accident.
  const { root } = await (await readFileResponse('/fs/tree?limit=1', signal)).json()
  const prefix = root === '/' ? '/' : `${root}/`
  if (typeof root !== 'string' || !root.startsWith('/') || !path.startsWith(prefix)) {
    throw new Error('This file is outside the configured file workspace.')
  }
  return `/fs/read?${new URLSearchParams({ path: path.slice(prefix.length) })}`
}

export default function FileWorkspace({ path, onBack }) {
  const name = workspaceFileName(path)
  const [revision, retry] = useState(0)
  const [view, setView] = useState(null)
  const [downloadError, setDownloadError] = useState('')
  const [downloading, setDownloading] = useState(false)
  const pdfView = usePdfView()
  const current = view?.revision === revision ? view : null

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let imageUrl
    void (async () => {
      try {
        const url = await fileReaderUrl(path, signal)
        const file = await (await readFileResponse(`${url}&meta=1`, signal)).json()
        const mime = file.mime_type
        let content
        if (!file.downloadable && (file.is_binary || mime === 'application/pdf' || RASTER_TYPES.has(mime))) {
          // These previews read the whole file, which the reader refuses past its cap.
          content = { kind: 'no-preview', text: TOO_LARGE }
        } else if (mime === 'application/pdf') {
          content = { kind: 'pdf', data: new Uint8Array(await (await readFileResponse(url, signal)).arrayBuffer()) }
        } else if (RASTER_TYPES.has(mime)) {
          const image = await (await readFileResponse(url, signal)).blob()
          if (signal.aborted) return
          imageUrl = URL.createObjectURL(image)
          content = { kind: 'image', src: imageUrl }
        } else if (!file.is_binary) {
          const response = await readFileResponse(`${url}&head=1`, signal)
          content = { kind: 'text', text: await response.text(), truncated: response.headers.has('X-Mobius-Truncated') }
        } else {
          content = { kind: 'no-preview', text: 'This file type doesn’t have a preview.' }
        }
        // A truncated head means the file is past the cap, even if it grew after metadata.
        const downloadUrl = file.downloadable && !content.truncated ? url : null
        if (!signal.aborted) setView({ ...content, url: downloadUrl, revision })
      } catch (error) {
        if (!signal.aborted) setView({ kind: 'error', text: error.message, revision })
      }
    })()
    return () => {
      controller.abort()
      if (imageUrl) URL.revokeObjectURL(imageUrl)
    }
  }, [path, revision])

  async function download() {
    if (!current?.url || downloading) return
    setDownloading(true)
    setDownloadError('')
    try {
      // The preview reads decode text for display; Download saves the exact bytes.
      saveBlobAs(await (await readFileResponse(`${current.url}&raw=1`)).blob(), name)
    } catch (error) {
      setDownloadError(error.message)
    } finally {
      setDownloading(false)
    }
  }

  return (
    <section className="file-workspace" aria-label={`File: ${name}`}>
      <header className="file-workspace__header">
        {onBack && <button type="button" onClick={onBack}>Back</button>}
        <div className="file-workspace__identity">
          <h2>{name}</h2>
          <p title={path}>{path}</p>
        </div>
        {current?.url && <button type="button" onClick={download} disabled={downloading}>{downloading ? 'Downloading…' : 'Download'}</button>}
      </header>
      {downloadError && <p className="file-workspace__status" role="alert">{downloadError}</p>}
      {!current && <p className="file-workspace__status" role="status">Opening file…</p>}
      {current?.kind === 'error' && <div className="file-workspace__status" role="alert">
        <p>{current.text}</p>
        <button type="button" onClick={() => retry(value => value + 1)}>Try again</button>
      </div>}
      {current?.kind === 'no-preview' && <p className="file-workspace__status">
        {current.text}{current.url && ' Use Download to open it in a compatible app.'}
      </p>}
      {current?.kind === 'text' && <>
        {current.truncated && <p className="file-workspace__status">
          Showing the beginning of a file too large to open here. Ask the agent to work with the whole file.
        </p>}
        <pre className="file-workspace__text" aria-label="File contents" tabIndex={0}>{current.text || 'Empty file'}</pre>
      </>}
      {current?.kind === 'image' && <div className="file-workspace__image">
        <img src={current.src} alt={name} onError={() => setView({
          kind: 'no-preview', text: 'This image couldn’t be displayed.', url: current.url, revision: current.revision,
        })} />
      </div>}
      {current?.kind === 'pdf' && <>
        {pdfView.shown && <ProjectToolbar>
          <PdfPages view={pdfView} />
          <PdfZoom view={pdfView} />
          <div className="project-toolbar__end">
            <ToolbarActions actions={pdfZoomActions(pdfView).map(action => ({ ...action, inMenu: true }))} />
          </div>
        </ProjectToolbar>}
        <ProjectPdfPreview title={name} data={current.data} view={pdfView} />
      </>}
    </section>
  )
}
