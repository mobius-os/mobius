/* Draws a live block (liveBlock.js) in its reply. Möbius owns the frame, its
   size and "Show code"; everything inside is what the agent wrote. `open`
   means the block's code is still being written. */
import { Suspense, lazy, useContext, useEffect, useRef, useState } from 'react'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'
import { DraftContext } from '../draftContext.js'
import { useNearViewport } from './blockViewport.js'
import { usePassiveSlot } from './passiveSlots.js'
import { liveHeightFor } from './liveHeights.js'

// The frame's code comes with the first block drawn, not with the app. The block
// has its height before that, so nothing moves when it arrives.
const LiveFrame = lazy(() => import('./LiveFrame.jsx').catch(() => ({ default: NotLoaded })))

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
  // One the reader has touched keeps running while its chat is open; the rest
  // take turns.
  const granted = usePassiveSlot('live', { wanted: !showCode && near && !hidden && !open, retained: !showCode && used && !hidden, distance })
  const openingWidth = useRef(null)
  const resized = useRef(false)
  // One drawn again after its chat or its view was away starts over, unused. Its
  // opening height is no guide once its width has changed.
  useEffect(() => {
    if (!hidden && !showCode) return
    setUsed(false)
    if (!resized.current) setHeight(liveHeightFor(block.html))
  }, [hidden, showCode, block.html])
  const offer = useRef(addToDraft)
  useEffect(() => { offer.current = addToDraft }, [addToDraft])
  const [onReport] = useState(() => report => {
    if (report.error) setError(report.error)
    else if (report.draft) offer.current?.(report.draft)
    else if (report.touched) setUsed(true)
    else if (report.height) {
      if (report.opening) openingWidth.current = report.width
      resized.current = report.width !== openingWidth.current
      setHeight(report.height)
    }
  })
  return <figure ref={ref} className="md-live">
    {showCode ? fallback : <div className="md-live__view" style={{ height }}>{granted ? <Suspense fallback={null}><LiveFrame block={block} onReport={onReport} /></Suspense> : null}</div>}
    <figcaption className="md-live__by">
      <span>{error ? `${block.title} stopped: ${error}` : open ? `${block.title}, not finished yet` : block.title}</span>
      <button type="button" onClick={() => { setShowCode(!showCode); setError('') }}>{showCode ? 'Hide code' : 'Show code'}</button>
    </figcaption>
  </figure>
}
