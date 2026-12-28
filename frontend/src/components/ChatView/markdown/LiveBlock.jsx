/* Draws a live block (liveBlock.js) in its reply. Möbius owns the frame, its
   size and "Show code"; everything inside is what the agent wrote. `open`
   means the block's code is still being written. */
import { useContext, useEffect, useRef, useState } from 'react'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'
import { DraftContext } from '../draftContext.js'
import { useNearViewport } from './blockViewport.js'
import { usePassiveSlot } from './passiveSlots.js'
import { THEME_TOKENS, liveDocument, liveReport, usesThree, watchTextBoxLeft } from './liveBlock.js'
import { liveHeightFor, rememberLiveHeight } from './liveHeights.js'

function currentTheme() {
  const style = getComputedStyle(document.documentElement)
  const theme = Object.fromEntries(THEME_TOKENS.map(name => [name, style.getPropertyValue(name).trim()]).filter(([, value]) => value))
  return { ...theme, '--scheme': document.documentElement.dataset.theme === 'light' ? 'light' : 'dark' }
}

function Frame({ block, onReport }) {
  const frame = useRef(null)
  const [source, setSource] = useState(null)
  const [key] = useState(() => crypto.getRandomValues(new Uint32Array(4)).join())
  useEffect(() => {
    let live = true
    const build = threeUrl => live && setSource(liveDocument(block.html, { theme: currentTheme(), origin: window.location.origin, threeUrl, key }))
    if (usesThree(block.html)) {
      import('./liveThree.js?worker&url').then(module => build(module.default), () => live && onReport({ error: 'the 3D library did not load' }))
    } else build()
    return () => { live = false }
  }, [block.html, key, onReport])
  useEffect(() => {
    const watch = new AbortController()
    const textBoxLeft = watchTextBoxLeft(document, watch.signal)
    const listen = event => {
      if (!frame.current || event.source !== frame.current.contentWindow) return
      const report = liveReport(event.data, key)
      if (report?.entered) {
        const box = textBoxLeft(event.timeStamp)
        if (box) box.focus({ preventScroll: true })
        else event.source.postMessage({ inside: true }, '*')
        return
      }
      if (report?.opening) rememberLiveHeight(block.html, report.height)
      if (report) onReport({ ...report, width: frame.current.clientWidth })
    }
    window.addEventListener('message', listen, { signal: watch.signal })
    return () => watch.abort()
  }, [block.html, key, onReport])
  useEffect(() => {
    // A theme arrives as new text in the page's one theme style (applyTheme.js).
    const style = document.getElementById('mobius-theme')
    if (!style) return undefined
    const observer = new MutationObserver(() => frame.current?.contentWindow?.postMessage({ theme: currentTheme() }, '*'))
    observer.observe(style, { childList: true, characterData: true, subtree: true })
    return () => observer.disconnect()
  }, [])
  // Should it try to open another page, the shell's own policy (response_policy
  // frame-src) refuses every site but this one.
  return source && <iframe ref={frame} title={block.title} srcDoc={source} sandbox="allow-scripts" />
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
    {showCode ? fallback : <div className="md-live__view" style={{ height }}>{granted ? <Frame block={block} onReport={onReport} /> : null}</div>}
    <figcaption className="md-live__by">
      <span>{error ? `${block.title} stopped: ${error}` : open ? `${block.title}, not finished yet` : block.title}</span>
      <button type="button" onClick={() => { setShowCode(!showCode); setError('') }}>{showCode ? 'Hide code' : 'Show code'}</button>
    </figcaption>
  </figure>
}
