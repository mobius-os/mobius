/* A read-only workspace view of the original file, using the owner filesystem reader. */
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ArrowLeft, Check, Code, Copy, Download, FileDocument, Search,
} from '@openai/apps-sdk-ui/components/Icon'
import { writeClipboardText } from '../../runtime/clipboard.js'
import { saveBlobAs } from '../../lib/saveFile.js'
import { fileExtension, workspaceFileName } from '../../lib/workspaceFile.js'
import { openWorkspaceFile, pictureUrl, readFileResponse } from '../../lib/workspaceFileReader.js'
import { IconButton } from '../FileView/FileControls.jsx'
import FileFind from '../FileView/FileFind.jsx'
import FileImageView from '../FileView/FileImageView.jsx'
import FilePdfView from '../FileView/FilePdfView.jsx'
import FileTextView from '../FileView/FileTextView.jsx'
import Spinner from '../ui/Spinner.jsx'
import './FileWorkspace.css'

const DONE_MS = 1400
// Formatting parses the whole file at once; a longer one opens as source.
const MAX_FORMATTED_CHARS = 500_000

/** True for a moment after `mark()`, for a button that confirms what it did. */
function useDone() {
  const [done, setDone] = useState(false)
  useEffect(() => {
    if (!done) return undefined
    const timer = setTimeout(() => setDone(false), DONE_MS)
    return () => clearTimeout(timer)
  }, [done])
  return [done, useCallback(() => setDone(true), [])]
}

function useWorkspaceFile(path) {
  const [attempt, setAttempt] = useState(0)
  const [file, setFile] = useState(null)
  useEffect(() => {
    const controller = new AbortController()
    let src
    openWorkspaceFile(path, controller.signal).then(opened => {
      if (controller.signal.aborted) return
      if (opened.kind === 'image') src = pictureUrl(opened)
      setFile({ ...opened, src })
    }, error => {
      if (!controller.signal.aborted) setFile({ kind: 'error', message: error.message })
    })
    return () => {
      controller.abort()
      if (src) URL.revokeObjectURL(src)
    }
  }, [attempt, path])
  const retry = () => { setFile(null); setAttempt(value => value + 1) }
  const fail = message => setFile(current => ({ kind: 'no-preview', message, url: current.url }))
  return [file, retry, fail]
}

/**
 * `reveal` ({ line }) names a line to open at; a new object asks again.
 * `onOpenLink` follows a link to another file.
 */
export default function FileWorkspace({ path, reveal, onBack, onOpenLink }) {
  const name = workspaceFileName(path)
  const [file, retry, fail] = useWorkspaceFile(path)
  const [source, setSource] = useState(!!reveal?.line)
  const [finding, setFinding] = useState(false)
  const [ready, setReady] = useState('')
  const [notice, setNotice] = useState('')
  const [downloading, setDownloading] = useState(false)
  const [copied, markCopied] = useDone()
  const [pathCopied, markPathCopied] = useDone()
  const scrollerRef = useRef(null)

  useEffect(() => { if (reveal?.line) setSource(true) }, [reveal])

  const hasText = typeof file?.text === 'string'
  const formattable = file?.kind === 'image' ? hasText
    : file?.kind === 'text' && ['md', 'markdown'].includes(fileExtension(path)) && file.text.length <= MAX_FORMATTED_CHARS
  const formatted = formattable && !source
  const shown = file?.kind === 'image' && hasText && source ? 'text' : file?.kind
  const mode = `${shown}:${formatted}`
  const markReady = useCallback(() => setReady(mode), [mode])
  // Text and PDFs report when they have something to show; the rest is immediate.
  const opening = !file || (['text', 'pdf'].includes(shown) && ready !== mode)
  const searchable = shown === 'text'
  const showSource = useCallback(() => {
    setSource(true)
    setNotice('This file couldn’t be formatted, so this is its source.')
  }, [])

  async function download() {
    if (downloading) return
    setDownloading(true)
    setNotice('')
    try {
      // The preview reads decode text for display; Download saves the exact bytes.
      saveBlobAs(await (await readFileResponse(`${file.url}&raw=1`)).blob(), name)
    } catch (error) {
      setNotice(error.message)
    } finally {
      setDownloading(false)
    }
  }
  async function copy(text, done) {
    if (await writeClipboardText(text)) done()
    else setNotice('Copying isn’t available in this browser.')
  }
  function closeFind() {
    setFinding(false)
    scrollerRef.current?.focus({ preventScroll: true })
  }
  function onKeyDown(event) {
    if (searchable && (event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'f') {
      event.preventDefault()
      setFinding(true)
      event.currentTarget.querySelector('.file-find input')?.select()
    } else if (event.key === 'Escape' && finding) {
      event.preventDefault()
      event.stopPropagation()
      closeFind()
    }
  }

  const folders = path.split('/').slice(2, -1)
  const place = <span className="file-workspace__folders">
    {(folders.length ? folders : ['data']).map((folder, index) => <span key={index}>{folder}</span>)}
  </span>
  return (
    <section className="file-workspace" aria-label={`File: ${name}`} onKeyDown={onKeyDown}>
      <header className="file-workspace__header">
        {onBack && <IconButton icon={ArrowLeft} label="Back" onClick={onBack} />}
        {finding && searchable
          ? <FileFind scrollerRef={scrollerRef} contentKey={ready} onClose={closeFind} />
          : <>
            <button type="button" className="file-workspace__path" title={`Copy path: ${path}`}
              aria-label={`Copy path: ${path}`} onClick={() => copy(path, markPathCopied)}>
              {/* The tab already names the file; without tabs the header does. */}
              {pathCopied ? 'Path copied' : onBack
                ? <span className="file-workspace__named"><strong>{name}</strong>{place}</span> : place}
            </button>
            {formattable && <IconButton icon={source ? FileDocument : Code}
              label={source ? 'Show formatted' : 'Show source'} onClick={() => { setNotice(''); setSource(!source) }} />}
            {searchable && <IconButton icon={Search} label="Find in file" onClick={() => setFinding(true)} />}
            {hasText && !file.truncated && <IconButton icon={copied ? Check : Copy}
              label={copied ? 'Copied' : 'Copy contents'} onClick={() => copy(file.text, markCopied)} />}
            {file?.url && <IconButton icon={Download} label={downloading ? 'Downloading…' : 'Download'}
              disabled={downloading} onClick={download} />}
          </>}
      </header>
      {notice && <p className="file-workspace__status" role="alert">{notice}</p>}
      {file?.truncated && <p className="file-workspace__status">
        Showing the beginning of a file too large to open here. Ask the agent to work with the whole file.
      </p>}
      <div className="file-workspace__view">
        {opening && <div className="file-workspace__opening"><Spinner size={20} label="Opening file" /></div>}
        {file?.kind === 'error' && <div className="file-workspace__status" role="alert">
          <p>{file.message}</p>
          <button type="button" className="file-workspace__retry" onClick={retry}>Try again</button>
        </div>}
        {file?.kind === 'no-preview' && <p className="file-workspace__status">
          {file.message}{file.url && ' Use Download to open it in a compatible app.'}
        </p>}
        {file && <div key={mode} className="file-workspace__content" data-opening={opening || undefined}>
          {shown === 'text' && <FileTextView path={path} text={file.text} formatted={formatted} reveal={reveal}
            scrollerRef={scrollerRef} onReady={markReady} onFormatFailed={showSource} onOpenLink={onOpenLink} />}
          {shown === 'image' && <FileImageView src={file.src} name={name}
            onError={() => (hasText ? setSource(true) : fail('This image couldn’t be displayed.'))} />}
          {shown === 'pdf' && <FilePdfView data={file.data} name={name} onReady={markReady} />}
        </div>}
      </div>
    </section>
  )
}
