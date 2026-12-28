/* What a file chip points at, shown while the pointer rests on it. */
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { captureLayoutSpace, clientPointToLayout } from '../../../lib/layoutSpace.js'
import { fileKind, workspaceFileName } from '../../../lib/workspaceFile.js'
import { fileReaderUrl, pictureUrl, readFileMeta, readPicture } from '../../../lib/workspaceFileReader.js'
import PanePortal from '../../ui/PanePortal.jsx'
import './FilePeek.css'

const EDGE = 8

function fileSize(bytes) {
  if (!Number.isFinite(bytes)) return ''
  if (bytes < 1000) return `${bytes} bytes`
  return bytes < 1e6 ? `${Math.round(bytes / 1000)} KB` : `${(bytes / 1e6).toFixed(1)} MB`
}

export default function FilePeek({ path, anchorRef, onClose }) {
  const cardRef = useRef(null)
  const [place, setPlace] = useState(null)
  const [detail, setDetail] = useState('')
  const [picture, setPicture] = useState(null)
  const isImage = fileKind(path) === 'image'

  useLayoutEffect(() => {
    const card = cardRef.current
    if (!card || !anchorRef.current) return
    const host = card.offsetParent || card.parentElement
    const space = captureLayoutSpace(host)
    const chip = anchorRef.current.getBoundingClientRect()
    const start = clientPointToLayout({ x: chip.left, y: chip.top }, space)
    const end = clientPointToLayout({ x: chip.right, y: chip.bottom }, space)
    const below = end.y + EDGE + card.offsetHeight + EDGE <= space.height
    setPlace({
      left: Math.max(EDGE, Math.min(start.x, space.width - card.offsetWidth - EDGE)),
      top: below ? end.y + EDGE : Math.max(EDGE, start.y - card.offsetHeight - EDGE),
    })
  }, [anchorRef, detail])

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let src
    void (async () => {
      const url = await fileReaderUrl(path, signal)
      const { size, mime_type: mime, downloadable } = await readFileMeta(url, signal)
      if (signal.aborted) return
      setDetail(fileSize(size))
      const contents = isImage && downloadable && await readPicture(url, { path, mime }, signal)
      if (!contents || signal.aborted) return
      src = pictureUrl(contents)
      setPicture(src)
    })().catch(error => { if (!signal.aborted) setDetail(error.message) })
    return () => { controller.abort(); if (src) URL.revokeObjectURL(src) }
  }, [isImage, path])

  // The card belongs to where the chip was, so it goes when that moves.
  useEffect(() => {
    const onKeyDown = event => { if (event.key === 'Escape') onClose() }
    document.addEventListener('scroll', onClose, { capture: true, passive: true })
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('scroll', onClose, { capture: true })
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [onClose])

  return (
    <PanePortal>
      <div ref={cardRef} className="file-peek" aria-hidden="true" style={place || { visibility: 'hidden' }}>
        {isImage && <div className="file-peek__picture">{picture && <img src={picture} alt="" />}</div>}
        <strong>{workspaceFileName(path)}</strong>
        {path.slice(0, path.lastIndexOf('/'))}
        <span>{detail}</span>
      </div>
    </PanePortal>
  )
}
