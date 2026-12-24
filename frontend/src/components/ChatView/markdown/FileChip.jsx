/* A file named in a message: its type and short name, opening beside the chat.
   Resting on it says where the file is, and shows a picture's contents. */
import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { workspaceFileHref, workspaceFileName } from '../../../lib/workspaceFile.js'
import FileKindIcon from '../../ui/FileKindIcon.jsx'
import { openInternalLink } from '../internalLink.js'
import './FileChip.css'

const FilePeek = lazy(() => import('./FilePeek.jsx').catch(() => ({ default: () => null })))
const PEEK_DELAY_MS = 320

export default function FileChip({ path, line, onInternalNav }) {
  const chipRef = useRef(null)
  const timerRef = useRef(0)
  const [peeking, setPeeking] = useState(false)
  const href = workspaceFileHref(path, line)

  useEffect(() => () => clearTimeout(timerRef.current), [])
  function look() {
    clearTimeout(timerRef.current)
    timerRef.current = setTimeout(() => setPeeking(true), PEEK_DELAY_MS)
  }
  function leave() {
    clearTimeout(timerRef.current)
    setPeeking(false)
  }

  return (
    <>
      <a
        ref={chipRef}
        className="file-chip"
        href={href}
        aria-label={line ? `${path}, line ${line}` : path}
        data-file-path={line ? `${path}:${line}` : path}
        onClick={event => { leave(); openInternalLink(event, href, onInternalNav) }}
        onPointerEnter={event => { if (event.pointerType === 'mouse') look() }}
        onPointerLeave={leave}
        onFocus={event => { if (event.currentTarget.matches(':focus-visible')) look() }}
        onBlur={leave}
      >
        <FileKindIcon path={path} />
        <span className="file-chip__name">{workspaceFileName(path)}</span>
        {line && <span className="file-chip__line">line {line}</span>}
      </a>
      {peeking && <Suspense fallback={null}><FilePeek path={path} anchorRef={chipRef} onClose={leave} /></Suspense>}
    </>
  )
}
