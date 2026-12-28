import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { BASE, isEphemeralAuth } from '../../api/client.js'
import { resolveProjectFile } from '../../lib/resolveWorkspaceFile.js'
import { fileKind } from '../../lib/workspaceFile.js'
import { RASTER_TYPES } from '../../lib/workspaceFileReader.js'
import { isPlainLeftClick } from '../ChatView/internalLink.js'
import { fileDocumentHtml } from '../FileView/fileDocument.js'
import { useFileDocument } from '../FileView/useFileDocument.js'

/** A project has no address for one file, so a link opened in a new tab leads
 *  to the project: a guest's page of it, or its place in the shell. */
function projectAddress(projectId) {
  return isEphemeralAuth()
    ? `${BASE}/shared/project/${encodeURIComponent(projectId)}`
    : `${BASE}/shell/?${new URLSearchParams({ project: projectId })}`
}

/** A project's Markdown file, as Möbius shows any Markdown file. A link to
 *  another file of the project opens it here. */
export default function ProjectMarkdown({ projectId, path, text, readFile, onOpenFile }) {
  const scrollerRef = useRef(null)
  const contentRef = useRef(null)
  const [html, setHtml] = useState('')
  const files = useMemo(() => ({
    resolve: resolveProjectFile, href: () => projectAddress(projectId),
  }), [projectId])
  useEffect(() => {
    let active = true
    fileDocumentHtml(text, path, files).then(value => { if (active) setHtml(value) })
    return () => { active = false }
  }, [files, path, text])

  const readPicture = useCallback(async (file, signal) => {
    if (fileKind(file) !== 'image') return null
    const response = await readFile(file, { signal })
    if (!response.ok) return null
    // A file that reads as text, as an SVG does, comes as JSON.
    if (response.headers.get('content-type')?.includes('application/json')) {
      const { mime_type: mime, content } = await response.json()
      return mime === 'image/svg+xml' ? { text: content } : null
    }
    const blob = await response.blob()
    return RASTER_TYPES.has(blob.type) ? { blob } : null
  }, [readFile])
  const openSection = useFileDocument({ contentRef, scrollerRef, html, readPicture })

  function onClick(event) {
    if (openSection(event)) return
    const file = event.target.closest?.('a[data-file-path]')?.dataset.filePath
    if (!file || !isPlainLeftClick(event)) return
    event.preventDefault()
    onOpenFile(file)
  }

  return (
    <div ref={scrollerRef} className="project-markdown" onClick={onClick}>
      {/* fileDocumentHtml sanitises everything it returns. */}
      <article ref={contentRef} className="file-document" dangerouslySetInnerHTML={{ __html: html }} />
    </div>
  )
}
