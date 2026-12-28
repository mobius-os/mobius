/* The frame of a live block (LiveBlock.jsx): it draws what the agent wrote and
   passes on what the frame tells. */
import { useEffect, useRef, useState } from 'react'
import { THEME_TOKENS, liveDocument, liveReport, usesThree, watchTextBoxLeft } from './liveDocument.js'
import { rememberLiveHeight } from './liveHeights.js'

function currentTheme() {
  const style = getComputedStyle(document.documentElement)
  const theme = Object.fromEntries(THEME_TOKENS.map(name => [name, style.getPropertyValue(name).trim()]).filter(([, value]) => value))
  return { ...theme, '--scheme': document.documentElement.dataset.theme === 'light' ? 'light' : 'dark' }
}

export default function LiveFrame({ block, onReport }) {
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
