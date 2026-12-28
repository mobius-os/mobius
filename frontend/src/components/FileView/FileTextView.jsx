/* A text file, either as numbered source lines or as a formatted document. */
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { codeRowsHtml, lineOffsets } from '../../lib/codeRows.js'
import { workspaceFileLink } from '../../lib/workspaceFile.js'
import { fileReaderUrl, pictureUrl, readFileMeta, readPicture } from '../../lib/workspaceFileReader.js'
import { isPlainLeftClick } from '../ChatView/internalLink.js'
import { fileLanguage, highlightFileText } from '../ChatView/markdown/fileHighlight.js'
import { fileDocumentHtml, headingSlug } from './fileDocument.js'
import { revealInScroller } from './fileScroll.js'
import { highlightRanges } from './highlightRanges.js'
import '../ChatView/markdown/codeColors.css'
import './fileDocument.css'

// Beyond this a file is one plain block: colouring it and giving every line an
// element would stall the page for text nobody reads that way.
export const MAX_ROWED_CHARS = 300_000

function contentHtml(text, path, formatted) {
  if (formatted) return fileDocumentHtml(text, path)
  return highlightFileText(text.replace(/\n$/, ''), fileLanguage(path)).then(codeRowsHtml)
}

/** Loads the pictures a document takes from its own folder. One that cannot
 *  load, such as a web badge the shell may not fetch, reads as its description. */
function useDocumentImages(rootRef, html) {
  useLayoutEffect(() => {
    const root = rootRef.current
    if (!root) return undefined
    const describe = event => {
      if (event.target.tagName === 'IMG') event.target.replaceWith(event.target.alt)
    }
    root.addEventListener('error', describe, true)
    return () => root.removeEventListener('error', describe, true)
  }, [html, rootRef])
  useEffect(() => {
    const images = [...(rootRef.current?.querySelectorAll('img[data-file-path]') || [])]
    if (!images.length) return undefined
    const controller = new AbortController()
    const { signal } = controller
    const urls = []
    for (const image of images) {
      void (async () => {
        const path = image.dataset.filePath
        const url = await fileReaderUrl(path, signal)
        const { mime_type: mime } = await readFileMeta(url, signal)
        const picture = await readPicture(url, { path, mime }, signal)
        if (signal.aborted) return
        if (!picture) throw new Error('not a picture')
        urls.push(pictureUrl(picture))
        image.src = urls.at(-1)
      })().catch(() => { if (!signal.aborted) image.replaceWith(image.alt) })
    }
    return () => { controller.abort(); urls.forEach(url => URL.revokeObjectURL(url)) }
  }, [html, rootRef])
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

  useDocumentImages(contentRef, html)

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
    const link = event.target.closest?.('a[href]')
    if (!link || !isPlainLeftClick(event)) return
    const href = link.getAttribute('href')
    if (href.startsWith('#')) {
      event.preventDefault()
      let name = href.slice(1)
      try { name = decodeURIComponent(name) } catch { /* used as written */ }
      const heading = [...contentRef.current.querySelectorAll('h1, h2, h3, h4, h5, h6')]
        .find(item => headingSlug(item.textContent) === name.toLowerCase())
      if (heading) revealInScroller(scrollerRef.current, heading, { always: true })
      return
    }
    const url = new URL(href, window.location.href)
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
