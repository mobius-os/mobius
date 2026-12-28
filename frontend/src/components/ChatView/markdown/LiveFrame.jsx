/* The frame of a live block (LiveBlock.jsx): it draws what the agent wrote and
   passes on what the frame tells. */
import { useEffect, useRef, useState } from 'react'
import PanePortal from '../../ui/PanePortal.jsx'
import { THEME_TOKENS, liveDocument, liveReport, usesThree, watchTextBoxLeft } from './liveDocument.js'
import { rememberLiveHeight } from './liveHeights.js'

function currentTheme() {
  const style = getComputedStyle(document.documentElement)
  const theme = Object.fromEntries(THEME_TOKENS.map(name => [name, style.getPropertyValue(name).trim()]).filter(([, value]) => value))
  return { ...theme, '--scheme': document.documentElement.dataset.theme === 'light' ? 'light' : 'dark' }
}

// How long after its first height a frame may still be drawing itself; its
// heights count as opening for a little less (liveDocument.js).
const MEASURED_AFTER_MS = 600
// One that never tells a height gives up its turn.
const MEASURE_LIMIT_MS = 4000

/** Draws a block once where nobody sees it, so its height is known before the
 *  reader reaches it. A browser lays out only a frame that is on screen. */
export function LiveMeasure({ block, width, onMeasured }) {
  const [told, setTold] = useState(false)
  const done = useRef(onMeasured)
  useEffect(() => { done.current = onMeasured }, [onMeasured])
  useEffect(() => {
    const timer = setTimeout(() => done.current(), told ? MEASURED_AFTER_MS : MEASURE_LIMIT_MS)
    return () => clearTimeout(timer)
  }, [told])
  const [onReport] = useState(() => report => { if (report.height || report.error) setTold(true) })
  return <PanePortal><div className="md-live-measure" style={{ width }} aria-hidden="true" inert>
    <LiveFrame block={block} onReport={onReport} />
  </div></PanePortal>
}

export default function LiveFrame({ block, onReport, onInput }) {
  const frame = useRef(null)
  const touches = useRef(0)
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
      if (report?.input) {
        if (report.input.type === 'touch') touches.current = report.input.touches
        onInput?.(report.input)
        return
      }
      if (report?.opening) rememberLiveHeight(block.html, report.height, frame.current.clientWidth)
      if (report) onReport(report)
    }
    window.addEventListener('message', listen, { signal: watch.signal })
    return () => watch.abort()
  }, [block.html, key, onReport, onInput])
  // A frame taken away or loaded again under a finger never tells that it was lifted.
  const [lifted] = useState(() => tell => {
    if (!touches.current) return
    touches.current = 0
    tell?.({ type: 'touch', touches: 0 })
  })
  useEffect(() => () => lifted(onInput), [lifted, onInput])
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
  return source && <iframe ref={frame} title={block.title} srcDoc={source} sandbox="allow-scripts" onLoad={() => lifted(onInput)} />
}
