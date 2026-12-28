import { useEffect, useState } from 'react'
import { fileDocumentHtml } from '../FileView/fileDocument.js'
import { workspaceFileLink } from '../../lib/workspaceFile.js'
import { isPlainLeftClick } from '../ChatView/internalLink.js'
import '../FileView/fileDocument.css'

// The shared page points links at /data files. A project's files are named from
// its own top folder, so that folder stands in for /data.
const ROOT = '/data/'

/** A project's Markdown file, as Möbius shows any Markdown file. A link to
 *  another file of the project opens it here. */
export default function ProjectMarkdown({ path, text, onOpenFile }) {
  const [html, setHtml] = useState('')
  useEffect(() => {
    let active = true
    fileDocumentHtml(text, ROOT + path).then(value => { if (active) setHtml(value) })
    return () => { active = false }
  }, [path, text])

  function onClick(event) {
    const link = event.target.closest?.('a[href]')
    if (!link || !isPlainLeftClick(event)) return
    const url = new URL(link.getAttribute('href'), window.location.href)
    const file = url.origin === window.location.origin && workspaceFileLink(url)
    if (!file) return
    event.preventDefault()
    onOpenFile(file.slice(ROOT.length))
  }

  return (
    <div className="project-markdown" onClick={onClick}>
      {/* fileDocumentHtml sanitises everything it returns. */}
      <article className="file-document" dangerouslySetInnerHTML={{ __html: html }} />
    </div>
  )
}
