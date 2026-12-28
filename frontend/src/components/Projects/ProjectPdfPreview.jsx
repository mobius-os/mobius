import { useEffect, useRef, useState } from 'react'
import ChevronLeft from 'lucide-react/dist/esm/icons/chevron-left.mjs'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import FileIcon from 'lucide-react/dist/esm/icons/file.mjs'
import Minus from 'lucide-react/dist/esm/icons/minus.mjs'
import MoveHorizontal from 'lucide-react/dist/esm/icons/move-horizontal.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import { ToolbarButton } from './ProjectToolbar.jsx'

export function projectPdfScale(natural, width, height, fit, zoom) {
  const available = Math.max(fit === 'width' ? 240 : 1, width - 28)
  const widthScale = Math.min(2, available / natural.width)
  const heightScale = Math.max(1, height - 28) / natural.height
  return (fit === 'page' ? Math.min(widthScale, heightScale) : widthScale) * zoom
}

// How a PDF is being read: its page, and how large it is drawn. The bar above
// the document holds the controls (PdfPages, PdfZoom, pdfZoomActions), so the
// view belongs to whoever draws both. `pages` is null while no document is on
// screen, so no control outlives the document it is for, and 0 while one loads.
export function usePdfView(defaultFit = 'width') {
  const [page, setPage] = useState(1)
  const [pages, setPages] = useState(null)
  const [size, setSize] = useState({ fit: defaultFit, zoom: 1 })
  return { page, setPage, pages, setPages, shown: pages !== null, ...size, setSize }
}

export function PdfPages({ view: { page, setPage, pages, shown } }) {
  if (!shown) return null
  return (
    <div className="project-toolbar__group">
      <ToolbarButton label="Previous PDF page" Icon={ChevronLeft} disabled={page <= 1} onClick={() => setPage(page - 1)} />
      <span className="project-pdf__count" aria-label={pages ? `Page ${page} of ${pages}` : 'Loading PDF…'}>{pages ? `${page} / ${pages}` : '…'}</span>
      <ToolbarButton label="Next PDF page" Icon={ChevronRight} disabled={!pages || page >= pages} onClick={() => setPage(page + 1)} />
    </div>
  )
}

// Zoom and fit, as the bar's actions: buttons in PdfZoom, and on a narrow bar
// rows of its ••• menu.
export function pdfZoomActions({ fit, zoom, setSize, shown }) {
  if (!shown) return []
  const step = by => () => setSize(size => ({ ...size, zoom: Math.min(3, Math.max(0.5, Math.round((size.zoom + by) * 100) / 100)) }))
  const fitTo = value => ({ checked: fit === value && zoom === 1, onClick: () => setSize({ fit: value, zoom: 1 }) })
  return [
    { id: 'zoom-in', label: 'Zoom in', Icon: Plus, disabled: zoom >= 3, stay: true, onClick: step(0.25) },
    { id: 'zoom-out', label: 'Zoom out', Icon: Minus, disabled: zoom <= 0.5, stay: true, onClick: step(-0.25) },
    { id: 'fit-page', label: 'Fit page', Icon: FileIcon, ...fitTo('page') },
    { id: 'fit-width', label: 'Fit width', Icon: MoveHorizontal, ...fitTo('width') },
  ]
}

export function PdfZoom({ view }) {
  if (!view.shown) return null
  const [zoomIn, zoomOut, ...fits] = pdfZoomActions(view)
  const percent = Math.round(view.zoom * 100)
  return (
    <div className="project-toolbar__group project-toolbar__wide" role="group" aria-label="Zoom">
      <ToolbarButton label={zoomOut.label} Icon={zoomOut.Icon} disabled={zoomOut.disabled} onClick={zoomOut.onClick} />
      <span className="project-pdf__count" aria-label={`Zoom ${percent} percent`}>{percent}%</span>
      <ToolbarButton label={zoomIn.label} Icon={zoomIn.Icon} disabled={zoomIn.disabled} onClick={zoomIn.onClick} />
      {fits.map(({ id, label, Icon, checked, onClick }) => (
        <ToolbarButton key={id} label={label} aria-pressed={checked} onClick={onClick}>
          <Icon size={14} aria-hidden="true" /><span className="project-toolbar__word">{label}</span>
        </ToolbarButton>
      ))}
    </div>
  )
}

// The document itself. `view` is usePdfView's, held by the bar's owner; a page
// shown without a bar (a thumbnail) keeps its own.
export default function ProjectPdfPreview({ data, title, defaultFit = 'width', view = null }) {
  const containerRef = useRef(null)
  const canvasRef = useRef(null)
  const [document, setDocument] = useState(null)
  const [renderVersion, setRenderVersion] = useState(0)
  const [error, setError] = useState('')
  const ownView = usePdfView(defaultFit)
  const { page: pageNumber, setPage: setPageNumber, setPages: setPageCount, fit, zoom } = view || ownView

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
      if (!active) return
      setError(cause?.message || 'The PDF could not be rendered.')
      setPageCount(null)
    })

    return () => {
      active = false
      setPageCount(null)
      void loadingTask?.destroy?.()
      void loadedDocument?.destroy?.()
    }
  }, [data, setPageCount, setPageNumber])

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

  // An empty file never starts loading, so it would otherwise wait forever.
  const failure = data && !data.byteLength ? 'The PDF file is empty.' : error
  if (failure) return (
    <div className="project-document__empty" role="alert">
      <h2>Couldn’t render this PDF</h2>
      <p>{failure}</p>
    </div>
  )

  return (
    <div className="project-pdf" aria-label={`${title} PDF preview`}>
      <div ref={containerRef} className="project-pdf__viewport">
        <canvas ref={canvasRef} role="img" aria-label={`${title}, page ${pageNumber}`} />
      </div>
    </div>
  )
}
