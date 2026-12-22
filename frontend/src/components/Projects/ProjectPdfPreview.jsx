import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import ChevronLeft from 'lucide-react/dist/esm/icons/chevron-left.mjs'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import Download from 'lucide-react/dist/esm/icons/download.mjs'
import FileIcon from 'lucide-react/dist/esm/icons/file.mjs'
import Minus from 'lucide-react/dist/esm/icons/minus.mjs'
import MoveHorizontal from 'lucide-react/dist/esm/icons/move-horizontal.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import ProjectToolbar, { ToolbarButton } from './ProjectToolbar.jsx'

export function projectPdfScale(natural, width, height, fit, zoom) {
  const available = Math.max(fit === 'width' ? 240 : 1, width - 28)
  const widthScale = Math.min(2, available / natural.width)
  const heightScale = Math.max(1, height - 28) / natural.height
  return (fit === 'page' ? Math.min(widthScale, heightScale) : widthScale) * zoom
}

// `controls` adds fit, zoom and Download to the page buttons. They are drawn in
// the `toolbar` element, a place in the bar already above the document; without
// one the document has a bar of its own.
export default function ProjectPdfPreview({ data, title, defaultFit = 'width', onDownload, controls = false, toolbar }) {
  const containerRef = useRef(null)
  const canvasRef = useRef(null)
  const [document, setDocument] = useState(null)
  const [pageNumber, setPageNumber] = useState(1)
  const [pageCount, setPageCount] = useState(0)
  const [renderVersion, setRenderVersion] = useState(0)
  const [error, setError] = useState('')
  const [fit, setFit] = useState(defaultFit)
  const [zoom, setZoom] = useState(1)

  useEffect(() => {
    if (!data?.byteLength) return undefined
    let active = true
    let loadingTask = null
    let loadedDocument = null
    setDocument(null)
    setPageNumber(1)
    setPageCount(0)
    setError('')

    void import('pdfjs-dist').then(pdfjs => {
      if (!active) return null
      pdfjs.GlobalWorkerOptions.workerSrc = '/vendor/pdfjs/pdf.worker.mjs'
      loadingTask = pdfjs.getDocument({ data: data.slice() })
      return loadingTask.promise
    }).then(nextDocument => {
      if (!nextDocument || !active) return
      loadedDocument = nextDocument
      setDocument(nextDocument)
      setPageCount(nextDocument.numPages)
    }).catch(cause => {
      if (active) setError(cause?.message || 'The PDF could not be rendered.')
    })

    return () => {
      active = false
      void loadingTask?.destroy?.()
      void loadedDocument?.destroy?.()
    }
  }, [data])

  useEffect(() => {
    const container = containerRef.current
    if (!container || typeof ResizeObserver === 'undefined') return undefined
    let frame = 0
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(() => setRenderVersion(version => version + 1))
    })
    observer.observe(container)
    return () => {
      cancelAnimationFrame(frame)
      observer.disconnect()
    }
  }, [])

  useEffect(() => {
    if (!document || !canvasRef.current || !containerRef.current) return undefined
    let active = true
    let renderTask = null
    let page = null

    void document.getPage(pageNumber).then(nextPage => {
      if (!active) return
      page = nextPage
      const canvas = canvasRef.current
      const context = canvas?.getContext('2d')
      if (!canvas || !context) throw new Error('The PDF canvas is unavailable.')
      const natural = page.getViewport({ scale: 1 })
      const scale = projectPdfScale(natural, containerRef.current.clientWidth, containerRef.current.clientHeight, fit, zoom)
      const viewport = page.getViewport({ scale })
      const outputScale = Math.min(2, window.devicePixelRatio || 1)
      canvas.width = Math.floor(viewport.width * outputScale)
      canvas.height = Math.floor(viewport.height * outputScale)
      canvas.style.width = `${Math.floor(viewport.width)}px`
      canvas.style.height = `${Math.floor(viewport.height)}px`
      renderTask = page.render({
        canvasContext: context,
        viewport,
        transform: outputScale === 1 ? null : [outputScale, 0, 0, outputScale, 0, 0],
      })
      return renderTask.promise
    }).then(() => {
      if (active) setError('')
    }).catch(cause => {
      if (active && cause?.name !== 'RenderingCancelledException') {
        setError(cause?.message || 'The PDF page could not be rendered.')
      }
    })

    return () => {
      active = false
      renderTask?.cancel?.()
      page?.cleanup?.()
    }
  }, [document, pageNumber, renderVersion, fit, zoom])

  if (error) return (
    <div className="project-document__empty" role="alert">
      <h2>Couldn’t render this PDF</h2>
      <p>{error}</p>
    </div>
  )

  const pages = (
    <div className="project-toolbar__group">
      <ToolbarButton label="Previous PDF page" Icon={ChevronLeft} disabled={pageNumber <= 1} onClick={() => setPageNumber(page => page - 1)} />
      <span className="project-pdf__count" aria-label={pageCount ? `Page ${pageNumber} of ${pageCount}` : 'Loading PDF…'}>{pageCount ? `${pageNumber} / ${pageCount}` : '…'}</span>
      <ToolbarButton label="Next PDF page" Icon={ChevronRight} disabled={!pageCount || pageNumber >= pageCount} onClick={() => setPageNumber(page => page + 1)} />
    </div>
  )
  const fitButton = (value, Icon, label) => (
    <ToolbarButton label={label} aria-pressed={fit === value && zoom === 1} onClick={() => { setFit(value); setZoom(1) }}>
      <Icon size={14} aria-hidden="true" /><span className="project-toolbar__wide">{label}</span>
    </ToolbarButton>
  )
  const bar = controls ? <>
    {pages}
    <div className="project-toolbar__group" role="group" aria-label="Zoom">
      <ToolbarButton label="Zoom out" Icon={Minus} disabled={zoom <= 0.5} onClick={() => setZoom(value => Math.max(0.5, Math.round((value - 0.25) * 100) / 100))} />
      <span className="project-pdf__count project-toolbar__wide" aria-label={`Zoom ${Math.round(zoom * 100)} percent`}>{Math.round(zoom * 100)}%</span>
      <ToolbarButton label="Zoom in" Icon={Plus} disabled={zoom >= 3} onClick={() => setZoom(value => Math.min(3, Math.round((value + 0.25) * 100) / 100))} />
      {fitButton('page', FileIcon, 'Fit page')}
      {fitButton('width', MoveHorizontal, 'Fit width')}
    </div>
    {onDownload && <ToolbarButton label="Download" Icon={Download} onClick={onDownload} />}
  </> : pages

  return (
    <div className="project-pdf" aria-label={`${title} PDF preview`}>
      {toolbar === undefined ? <ProjectToolbar>{bar}</ProjectToolbar> : toolbar && createPortal(bar, toolbar)}
      <div ref={containerRef} className="project-pdf__viewport">
        <canvas ref={canvasRef} role="img" aria-label={`${title}, page ${pageNumber}`} />
      </div>
    </div>
  )
}
