/* A text file, either as numbered source lines or as a formatted document. */
import { useEffect, useRef, useState } from 'react'
import { codeRowsHtml, lineOffsets } from '../../lib/codeRows.js'
import { workspaceFileLink } from '../../lib/workspaceFile.js'
import { fileReaderUrl, readFileMeta, readPicture } from '../../lib/workspaceFileReader.js'
import { isPlainLeftClick } from '../ChatView/internalLink.js'
import { fileLanguage, highlightFileText } from '../ChatView/markdown/fileHighlight.js'
import { fileDocumentHtml } from './fileDocument.js'
import { revealInScroller } from './fileScroll.js'
import { highlightRanges } from './highlightRanges.js'
import { useFileDocument } from './useFileDocument.js'
import '../ChatView/markdown/codeColors.css'

// Beyond this a file is one plain block: colouring it and giving every line an
// element would stall the page for text nobody reads that way.
export const MAX_ROWED_CHARS = 300_000

function contentHtml(text, path, formatted) {
  if (formatted) return fileDocumentHtml(text, path)
  return highlightFileText(text.replace(/\n$/, ''), fileLanguage(path)).then(codeRowsHtml)
}

async function readDocumentPicture(path, signal) {
  const url = await fileReaderUrl(path, signal)
  const { mime_type: mime } = await readFileMeta(url, signal)
  return readPicture(url, { path, mime }, signal)
}

export default function FileTextView({ path, text, formatted, reveal, scrollerRef, onReady, onFormatFailed, onOpenLink }) {
  const contentRef = useRef(null)
  const [html, setHtml] = useState(null)
  const plain = !formatted && text.length > MAX_ROWED_CHARS

  useEffect(() => {
    if (plain) { onReady(); return undefined }
    let active = true
    contentHtml(text, path, formatted).then(value => {
      if (!active) return
      setHtml(value)
      onReady()
    }).catch(() => { if (active) onFormatFailed() })
    return () => { active = false }
  }, [formatted, onFormatFailed, onReady, path, plain, text])

  const openSection = useFileDocument({ contentRef, scrollerRef, html, readPicture: readDocumentPicture })

  useEffect(() => {
    const at = plain && reveal?.line ? lineOffsets(text, reveal.line) : null
    if (!at) return undefined
    const range = document.createRange()
    range.setStart(contentRef.current.firstChild, at[0])
    range.setEnd(contentRef.current.firstChild, at[1])
    revealInScroller(scrollerRef.current, range, { always: true })
    return highlightRanges('file-line', [range])
  }, [plain, reveal, scrollerRef, text])

  useEffect(() => {
    if (!reveal?.line || html == null || formatted) return undefined
    const row = contentRef.current?.querySelector(`[data-line="${reveal.line}"]`)
    if (!row) return undefined
    row.classList.add('code-row--target')
    revealInScroller(scrollerRef.current, row, { always: true })
    return () => row.classList.remove('code-row--target')
  }, [formatted, html, reveal, scrollerRef])

  function onClick(event) {
    if (openSection(event)) return
    const link = event.target.closest?.('a[href]')
    if (!link || !isPlainLeftClick(event)) return
    const url = new URL(link.getAttribute('href'), window.location.href)
    if (url.origin === window.location.origin && workspaceFileLink(url)) {
      event.preventDefault()
      onOpenLink(url)
    }
  }

  return (
    <div ref={scrollerRef} className="file-workspace__scroll" tabIndex={0} role="group" aria-label="File contents" onClick={onClick}>
      {plain && <pre ref={contentRef} className="file-plain">{text}</pre>}
      {!plain && html != null && (html
        // highlightFileText and fileDocumentHtml sanitise everything they return.
        ? <div ref={contentRef} className={formatted ? 'file-document' : 'file-code'} dangerouslySetInnerHTML={{ __html: html }} />
        : <p className="file-workspace__status">Empty file</p>)}
    </div>
  )
}
