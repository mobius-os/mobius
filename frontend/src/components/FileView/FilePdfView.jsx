/* A PDF as one continuous scroll. Only pages near the viewport are drawn, so a
   long document costs no more memory than a short one; each drawn page carries
   its text, so it can be selected. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronUp, Minus, Plus } from '@openai/apps-sdk-ui/components/Icon'
import { FloatingControls, IconButton } from './FileControls.jsx'
import useIdleControls from './useIdleControls.js'

const MAX_FITTED_WIDTH = 820
const ZOOM_STEP = 1.2
const MIN_ZOOM = 0.4
const MAX_ZOOM = 4

function PdfPage({ pdfjs, pdf, number, width, estimate, scrollerRef, onPage }) {
  const pageRef = useRef(null)
  const canvasRef = useRef(null)
  const textRef = useRef(null)
  const [near, setNear] = useState(false)
  const [size, setSize] = useState(estimate)

  useEffect(() => {
    const element = pageRef.current
    onPage(number, element)
    const observer = new IntersectionObserver(
      ([entry]) => setNear(entry.isIntersecting),
      { root: scrollerRef.current, rootMargin: '100% 0px' },
    )
    observer.observe(element)
    return () => { observer.disconnect(); onPage(number, null) }
  }, [number, onPage, scrollerRef])

  useEffect(() => {
    if (!near || !width) return undefined
    let active = true
    let drawing = null
    let textLayer = null
    let page = null
    const canvas = canvasRef.current
    const text = textRef.current
    void (async () => {
      page = await pdf.getPage(number)
      if (!active) return
      const natural = page.getViewport({ scale: 1 })
      setSize(current => (current.width === natural.width && current.height === natural.height
        ? current : { width: natural.width, height: natural.height }))
      const viewport = page.getViewport({ scale: width / natural.width })
      const density = Math.min(2, window.devicePixelRatio || 1)
      // Drawn off screen and swapped in whole, so zooming never flashes white.
      const next = document.createElement('canvas')
      next.width = Math.floor(viewport.width * density)
      next.height = Math.floor(viewport.height * density)
      drawing = page.render({
        canvasContext: next.getContext('2d'), viewport,
        transform: density === 1 ? null : [density, 0, 0, density, 0, 0],
      })
      await drawing.promise
      if (!active) return
      canvas.width = next.width
      canvas.height = next.height
      canvas.getContext('2d').drawImage(next, 0, 0)
      text.replaceChildren()
      text.style.setProperty('--total-scale-factor', viewport.scale)
      textLayer = new pdfjs.TextLayer({ textContentSource: page.streamTextContent(), container: text, viewport })
      await textLayer.render()
    })().catch(() => { /* cancelled, or one page that cannot be drawn: the rest still read */ })
    return () => {
      active = false
      drawing?.cancel?.()
      textLayer?.cancel?.()
      page?.cleanup?.()
    }
  }, [near, number, pdf, pdfjs, width])

  // Far pages give their pixels back; the page keeps its place in the scroll.
  useEffect(() => {
    if (near) return
    canvasRef.current.width = 0
    canvasRef.current.height = 0
    textRef.current.replaceChildren()
  }, [near])

  return (
    <div ref={pageRef} className="file-pdf__page" role="group" aria-label={`Page ${number}`}
      style={{ width, height: width * size.height / size.width }}>
      <canvas ref={canvasRef} aria-hidden="true" />
      <div ref={textRef} className="file-pdf__text" />
    </div>
  )
}

export default function FilePdfView({ data, name, onReady }) {
  const rootRef = useRef(null)
  const scrollerRef = useRef(null)
  const pages = useRef(new Map())
  const [opened, setOpened] = useState(null)
  const [error, setError] = useState(false)
  const [panelWidth, setPanelWidth] = useState(0)
  const [zoom, setZoom] = useState(1)
  const [current, setCurrent] = useState(1)
  const idle = useIdleControls(rootRef)

  useEffect(() => {
    let active = true
    let loading = null
    void (async () => {
      const pdfjs = await import('pdfjs-dist')
      if (!active) return
      pdfjs.GlobalWorkerOptions.workerSrc = '/vendor/pdfjs/pdf.worker.mjs'
      // pdf.js takes the bytes it is given away from the caller.
      loading = pdfjs.getDocument({ data: data.slice() })
      const pdf = await loading.promise
      const { width, height } = (await pdf.getPage(1)).getViewport({ scale: 1 })
      if (active) setOpened({ pdfjs, pdf, estimate: { width, height } })
    })().catch(() => { if (active) setError(true) })
    return () => { active = false; void loading?.destroy?.() }
  }, [data])

  useEffect(() => { if (opened || error) onReady() }, [error, onReady, opened])

  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => setPanelWidth(entry.contentRect.width))
    observer.observe(scrollerRef.current)
    return () => observer.disconnect()
  }, [])

  const keepPage = useCallback((number, element) => {
    if (element) pages.current.set(number, element)
    else pages.current.delete(number)
  }, [])

  const count = opened?.pdf.numPages || 0
  const width = Math.floor(Math.min(MAX_FITTED_WIDTH, Math.max(0, panelWidth)) * zoom)

  // Zooming or resizing keeps the same place in the document in view.
  const place = useRef(0)
  useEffect(() => {
    const scroller = scrollerRef.current
    scroller.scrollTop = place.current * scroller.scrollHeight
  }, [width])

  // Several pages can fit on screen, and the last ones cannot reach the top, so
  // a page asked for by button stays current until the reader scrolls by hand.
  const turned = useRef(false)
  const takeOver = () => { turned.current = false }

  function onScroll() {
    const scroller = scrollerRef.current
    place.current = scroller.scrollTop / Math.max(1, scroller.scrollHeight)
    if (turned.current) return
    const reading = scroller.scrollTop + scroller.clientHeight * 0.4
    const atStart = scroller.scrollTop <= 0
    const atEnd = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2
    let page = 1
    while (!atStart && page < count && (atEnd || pages.current.get(page + 1)?.offsetTop <= reading)) page += 1
    setCurrent(page)
  }
  function turnTo(page) {
    turned.current = true
    setCurrent(page)
    const element = pages.current.get(page)
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    scrollerRef.current.scrollTo({
      top: page === 1 ? 0 : element.offsetTop - 12, behavior: still ? 'auto' : 'smooth',
    })
  }
  const zoomBy = useCallback(factor => {
    setZoom(value => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, value * factor)))
  }, [])

  // Pinching a trackpad, or scrolling with Ctrl, zooms the document only.
  useEffect(() => {
    const scroller = scrollerRef.current
    const onWheel = event => {
      if (!event.ctrlKey && !event.metaKey) return
      event.preventDefault()
      zoomBy(Math.exp(-Math.max(-60, Math.min(60, event.deltaY)) * 0.004))
    }
    scroller.addEventListener('wheel', onWheel, { passive: false })
    return () => scroller.removeEventListener('wheel', onWheel)
  }, [zoomBy])

  return (
    <div ref={rootRef} className="file-pdf">
      <div ref={scrollerRef} className="file-workspace__scroll file-pdf__scroll" tabIndex={0}
        role="group" aria-label={`${name} pages`} onScroll={onScroll}
        onWheel={takeOver} onPointerDown={takeOver} onKeyDown={takeOver}>
        {error && <p className="file-workspace__status" role="alert">This PDF couldn’t be shown. Use Download to open it in another app.</p>}
        {opened && width > 0 && Array.from({ length: count }, (_, index) => (
          <PdfPage key={index + 1} {...opened} number={index + 1} width={width}
            scrollerRef={scrollerRef} onPage={keepPage} />
        ))}
      </div>
      {count > 0 && (
        <FloatingControls idle={idle} label="Pages and zoom">
          <IconButton icon={ChevronUp} label="Previous page" disabled={current <= 1} onClick={() => turnTo(current - 1)} />
          <output aria-label="Page">{current} of {count}</output>
          <IconButton icon={ChevronDown} label="Next page" disabled={current >= count} onClick={() => turnTo(current + 1)} />
          <span className="file-controls__gap" />
          <IconButton icon={Minus} label="Zoom out" disabled={zoom <= MIN_ZOOM} onClick={() => zoomBy(1 / ZOOM_STEP)} />
          <output aria-label="Zoom level">{Math.round(zoom * 100)}%</output>
          <IconButton icon={Plus} label="Zoom in" disabled={zoom >= MAX_ZOOM} onClick={() => zoomBy(ZOOM_STEP)} />
        </FloatingControls>
      )}
    </div>
  )
}
