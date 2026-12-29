/* One picture filling the file panel: scroll or pinch to zoom, drag to move,
   double-click for reading size. Scale 1 is the picture fitted to the panel. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Minus, Plus } from '@openai/apps-sdk-ui/components/Icon'
import {
  clampImageTransform, hasPanRoom, imageScaleCeiling, readingZoomScale, zoomImageAround,
} from '../ChatView/markdown/imageTransform.js'
import { captureLayoutSpace, clientPointToLayout } from '../../lib/layoutSpace.js'
import { FloatingControls, IconButton } from './FileControls.jsx'
import useIdleControls from './useIdleControls.js'

const FITTED = { scale: 1, x: 0, y: 0 }
const STEP = 1.25
const WHEEL_RATE = 0.003
const DOUBLE_TAP_MS = 320

const midpoint = (a, b) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 })
const distance = (a, b) => Math.hypot(a.x - b.x, a.y - b.y)

export default function FileImageView({ src, name, onError }) {
  const stageRef = useRef(null)
  const imageRef = useRef(null)
  const pointers = useRef(new Map())
  const tap = useRef(null)
  const touching = useRef(false)
  const [transform, setTransform] = useState(FITTED)
  const [smooth, setSmooth] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [fitted, setFitted] = useState(null)
  const idle = useIdleControls(stageRef)

  const metrics = useCallback(() => {
    const stage = stageRef.current
    const image = imageRef.current
    return {
      baseWidth: image.offsetWidth,
      baseHeight: image.offsetHeight,
      viewportWidth: stage.clientWidth,
      viewportHeight: stage.clientHeight,
      naturalWidth: image.naturalWidth,
      dpr: window.devicePixelRatio || 1,
    }
  }, [])

  const zoomTo = useCallback((nextScale, point) => {
    const measured = metrics()
    const centre = { x: measured.viewportWidth / 2, y: measured.viewportHeight / 2 }
    setTransform(current => zoomImageAround(
      current,
      typeof nextScale === 'function' ? nextScale(current.scale) : nextScale,
      point || centre, centre, measured,
    ))
  }, [metrics])

  const pointOf = event => clientPointToLayout(
    { x: event.clientX, y: event.clientY }, captureLayoutSpace(stageRef.current),
  )

  // The panel can be resized or split while the picture is zoomed.
  useEffect(() => {
    const observer = new ResizeObserver(() => {
      const measured = metrics()
      if (!measured.baseWidth) return
      setFitted(measured.baseWidth / measured.naturalWidth)
      setTransform(current => clampImageTransform(current, measured))
    })
    observer.observe(stageRef.current)
    observer.observe(imageRef.current)
    return () => observer.disconnect()
  }, [metrics])

  // React's wheel listener is passive, so the page could scroll or zoom too.
  useEffect(() => {
    const stage = stageRef.current
    const onWheel = event => {
      event.preventDefault()
      setSmooth(false)
      const pixels = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? stage.clientHeight : 1)
      const point = clientPointToLayout({ x: event.clientX, y: event.clientY }, captureLayoutSpace(stage))
      zoomTo(scale => scale * Math.exp(-Math.max(-120, Math.min(120, pixels)) * WHEEL_RATE), point)
    }
    stage.addEventListener('wheel', onWheel, { passive: false })
    return () => stage.removeEventListener('wheel', onWheel)
  }, [zoomTo])

  function toggleZoom(point) {
    setSmooth(true)
    zoomTo(transform.scale > 1 ? 1 : readingZoomScale(metrics()), point)
  }
  function step(factor) {
    setSmooth(true)
    zoomTo(scale => scale * factor)
  }

  function onPointerDown(event) {
    touching.current = event.pointerType === 'touch'
    if (event.button !== 0 || event.target.closest('button')) return
    event.currentTarget.setPointerCapture(event.pointerId)
    pointers.current.set(event.pointerId, pointOf(event))
    setSmooth(false)
    setDragging(hasPanRoom(transform.scale, metrics()))
    tap.current = pointers.current.size === 1
      ? { point: pointOf(event), previous: tap.current?.ended, moved: false } : null
  }
  function onPointerMove(event) {
    const from = pointers.current.get(event.pointerId)
    if (!from) return
    const to = pointOf(event)
    pointers.current.set(event.pointerId, to)
    if (tap.current && distance(tap.current.point, to) > 8) tap.current.moved = true
    const other = [...pointers.current].find(([id]) => id !== event.pointerId)?.[1]
    const [before, after] = other ? [midpoint(from, other), midpoint(to, other)] : [from, to]
    const measured = metrics()
    setTransform(current => clampImageTransform({
      ...current, x: current.x + after.x - before.x, y: current.y + after.y - before.y,
    }, measured))
    if (other) zoomTo(scale => scale * distance(to, other) / Math.max(1, distance(from, other)), after)
  }
  function onPointerEnd(event) {
    if (!pointers.current.delete(event.pointerId)) return
    if (!pointers.current.size) setDragging(false)
    const finished = tap.current
    // A mouse has dblclick. Only some browsers send it for touch, so two taps
    // are counted here and a touch's own dblclick is ignored.
    if (event.type !== 'pointerup' || event.pointerType !== 'touch' || !finished || finished.moved) return
    const now = event.timeStamp
    if (finished.previous && now - finished.previous.at < DOUBLE_TAP_MS
      && distance(finished.previous.point, finished.point) < 28) {
      tap.current = null
      toggleZoom(finished.point)
    } else tap.current = { ended: { at: now, point: finished.point } }
  }
  function onKeyDown(event) {
    if (event.ctrlKey || event.metaKey || event.altKey) return
    if (event.key === '+' || event.key === '=') step(STEP)
    else if (event.key === '-') step(1 / STEP)
    else if (event.key === '0') { setSmooth(true); setTransform(FITTED) }
    else return
    event.preventDefault()
  }

  const ceiling = imageRef.current ? imageScaleCeiling(metrics()) : Infinity
  return (
    <div
      ref={stageRef}
      className="file-image"
      data-dragging={dragging || undefined}
      tabIndex={0}
      role="group"
      aria-label={`${name}. Scroll to zoom, drag to move.`}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerEnd}
      onPointerCancel={onPointerEnd}
      onDoubleClick={event => {
        if (!touching.current && !event.target.closest('button')) toggleZoom(pointOf(event))
      }}
      onKeyDown={onKeyDown}
    >
      <img
        ref={imageRef}
        src={src}
        alt={name}
        draggable={false}
        onError={onError}
        data-smooth={smooth || undefined}
        style={{
          transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
          borderRadius: `${12 / transform.scale}px`,
        }}
      />
      <FloatingControls idle={idle} label="Zoom">
        <IconButton icon={Minus} label="Zoom out" disabled={transform.scale <= 1} onClick={() => step(1 / STEP)} />
        <output aria-label="Zoom level">{fitted ? `${Math.round(fitted * transform.scale * 100)}%` : ''}</output>
        <IconButton icon={Plus} label="Zoom in" disabled={transform.scale >= ceiling} onClick={() => step(STEP)} />
        <button type="button" className="file-controls__text" disabled={transform.scale <= 1}
          onClick={() => { setSmooth(true); setTransform(FITTED) }}>Fit</button>
      </FloatingControls>
    </div>
  )
}
