/* Draws a live block (liveBlock.js) in its reply. Möbius owns the frame, its
   size and "Show code"; everything inside is what the agent wrote. `open`
   means the block's code is still being written. */
import { Suspense, lazy, useContext, useEffect, useRef, useState } from 'react'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'
import { DraftContext } from '../draftContext.js'
import { ChatReaderContext } from '../chatReaderContext.js'
import { useNearViewport } from './blockViewport.js'
import { createPassiveSlots, usePassiveSlot } from './passiveSlots.js'
import { liveHeightFor, liveHeightKnown } from './liveHeights.js'

// The frame's code comes with the first block drawn, not with the app. The block
// has its height before that, so nothing moves when it arrives.
const loadFrame = () => import('./LiveFrame.jsx')
const LiveFrame = lazy(() => loadFrame().catch(() => ({ default: NotLoaded })))
const LiveMeasure = lazy(() => loadFrame().then(module => ({ default: module.LiveMeasure }), () => ({ default: () => null })))
// Blocks are measured one at a time, the newest first: a chat opens at its end.
const measuring = createPassiveSlots(1)
let blocks = 0

function NotLoaded({ onReport }) {
  useEffect(() => { onReport({ error: 'it did not load' }) }, [onReport])
  return null
}

export default function LiveBlock({ block, open, fallback }) {
  const hidden = useContext(ChatSurfaceHiddenContext)
  const addToDraft = useContext(DraftContext)
  const [ref, { near, distance }] = useNearViewport()
  const [height, setHeight] = useState(() => liveHeightFor(block.html))
  const [used, setUsed] = useState(false)
  const [showCode, setShowCode] = useState(false)
  const [error, setError] = useState('')
  // A frame is not taken away under the finger or wheel that is scrolling it.
  const [staying, setStaying] = useState(false)
  // One the reader has touched keeps running while its chat is open; the rest
  // take turns.
  const granted = usePassiveSlot('live', { wanted: !showCode && (near || staying) && !hidden && !open, retained: !showCode && used && !hidden, distance })
  const touched = useRef(false)
  touched.current = used
  // A change of size the reader did not make waits until it cannot move what
  // they read, scroll or select; one that is due `now` replaces one that waits.
  const reader = useContext(ChatReaderContext)
  const waiting = useRef(null)
  const shown = useRef(height)
  shown.current = height
  const [resize] = useState(() => (next, now = false) => {
    waiting.current?.()
    waiting.current = now || next === shown.current ? null : reader.whenYields(() => setHeight(next))
    if (now) setHeight(next)
  })
  useEffect(() => () => waiting.current?.(), [])
  useEffect(() => {
    if (near) setStaying(true)
    else if (staying) return reader.whenYields(() => setStaying(false))
    return undefined
  }, [near, staying, reader])
  // Its height at this width is learned before the reader gets here.
  const view = useRef(null)
  const [width, setWidth] = useState(0)
  const [known, setKnown] = useState(false)
  const [turn] = useState(() => -(blocks += 1))
  useEffect(() => {
    if (!view.current || typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(([{ target }]) => { if (target.clientWidth) setWidth(target.clientWidth) })
    observer.observe(view.current)
    return () => observer.disconnect()
  }, [showCode])
  useEffect(() => {
    const learned = liveHeightKnown(block.html, width)
    setKnown(learned)
    if (learned && !touched.current) resize(liveHeightFor(block.html))
  }, [block.html, width, resize])
  const measured = () => { resize(liveHeightFor(block.html)); setKnown(true) }
  const measure = usePassiveSlot('live', { wanted: width > 0 && !known && !near && !used && !hidden && !open && !showCode, retained: false, distance: turn }, measuring)
  // One drawn again after its chat or its view was away starts over, unused.
  useEffect(() => {
    if (!hidden && !showCode) return
    setUsed(false)
    if (known) resize(liveHeightFor(block.html), true)
  }, [hidden, showCode, block.html, known, resize])
  const offer = useRef(addToDraft)
  useEffect(() => { offer.current = addToDraft }, [addToDraft])
  const [onReport] = useState(() => report => {
    if (report.error) setError(report.error)
    else if (report.draft) offer.current?.(report.draft)
    else if (report.touched) { touched.current = true; setUsed(true) }
    else if (report.height) {
      if (report.opening) setKnown(true)
      resize(report.height, touched.current)
    }
  })
  return <figure ref={ref} className={used ? 'md-live md-live--used' : 'md-live'}>
    {measure ? <Suspense fallback={null}><LiveMeasure key={`${width} ${block.html}`} block={block} width={width} onMeasured={measured} /></Suspense> : null}
    {showCode ? fallback : <div ref={view} className="md-live__view" style={{ height }}>{granted ? <Suspense fallback={null}><LiveFrame block={block} onReport={onReport} onInput={reader.frameInput} /></Suspense> : null}</div>}
    <figcaption className="md-live__by">
      <span>{error ? `${block.title} stopped: ${error}` : open ? `${block.title}, not finished yet` : block.title}</span>
      <button type="button" onClick={() => { setShowCode(!showCode); setError('') }}>{showCode ? 'Hide code' : 'Show code'}</button>
    </figcaption>
  </figure>
}
