/* A `mobius-widget` block in an assistant reply: the saved home-screen widget,
   playable right here, with its sizes and an Add to home screen button that
   hands the spec to the Möbius phone app. See widgetBlock.js and
   lib/widgets/previewFrame.js; the frame itself is backend/app/widgets/
   preview-frame.html, and the skill is widgets.md. */
import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { BASE, apiFetch } from '../../../api/client.js'
import {
  WIDGET_FRAME_CHROME, WIDGET_FRAME_PATH, WIDGET_PREVIEW_SIZES, WIDGET_SIZE_ORDER, defaultWidgetSize, widgetOpenUrl,
} from '../../../lib/widgets/previewFrame.js'
import { addWidgetToHomeScreen, nativeWidgets } from '../../../lib/widgets/nativeWidgets.js'
import './WidgetBlock.css'

const SIZE_LABELS = { small: 'Small', medium: 'Medium', large: 'Large' }
const isDark = () => typeof document !== 'undefined' && document.documentElement.dataset.theme === 'dark'

async function fetchJson(path) {
  const response = await apiFetch(path, { timeoutMs: 10000 })
  if (response.status === 404) return null
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  return response.json()
}

// While a chat shows a live-data widget, fetch its data again this often.
const DATA_REFETCH_MS = 60 * 60 * 1000

// A key that reads only this widget's data, for the phone it is added to.
async function mintDataKey(id) {
  const response = await apiFetch(`/widgets/${id}/data-key`, { method: 'POST', timeoutMs: 10000 })
  if (!response.ok) throw new Error('The widget’s data key could not be made.')
  return (await response.json()).key
}

const ADD_MESSAGES = {
  requested: 'Your phone is asking where to put it.',
  unsupported: 'Saved on this phone. Long-press your home screen, choose Widgets, then Möbius, and pick it.',
}

export default function WidgetBlock({ block, onInternalNav }) {
  const widget = useQuery({ queryKey: ['widget', block.id], queryFn: () => fetchJson(`/widgets/${block.id}`) })
  const spec = widget.data?.spec || null
  // The frame has no network, so live data is fetched here and handed to it.
  const live = useQuery({
    queryKey: ['widget-data', block.id, widget.data?.revision],
    queryFn: () => fetchJson(`/widgets/${block.id}/data`),
    enabled: Boolean(spec?.data),
    refetchInterval: DATA_REFETCH_MS,
  })
  const liveMessage = { data: live.data?.data ?? null, dataAt: live.data?.at ?? null }
  const sizes = useMemo(() => WIDGET_SIZE_ORDER.filter(s => spec?.layouts?.[s]), [spec])
  const [size, setSize] = useState(null)
  const shown = size && sizes.includes(size) ? size : defaultWidgetSize(spec)
  const frameRef = useRef(null)
  const readyRef = useRef(false)
  const [result, setResult] = useState(null)
  const [adding, setAdding] = useState(false)
  const native = nativeWidgets()

  // (Re)load the frame's widget whenever the saved spec changes.
  const sendInit = () => {
    const frame = frameRef.current?.contentWindow
    if (!frame || !readyRef.current || !spec) return
    frame.postMessage({ type: 'init', spec, size: shown, box: WIDGET_PREVIEW_SIZES[shown], dark: isDark(), ...liveMessage }, '*')
  }
  useEffect(sendInit, [spec]) // eslint-disable-line react-hooks/exhaustive-deps

  // Newer data redraws the widget and keeps its state, as a phone's refresh does.
  useEffect(() => {
    if (!readyRef.current || !live.data) return
    frameRef.current?.contentWindow?.postMessage({ type: 'data', ...liveMessage }, '*')
  }, [live.data]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const onMessage = event => {
      if (!frameRef.current || event.source !== frameRef.current.contentWindow) return
      const message = event.data || {}
      if (message.type === 'ready') { readyRef.current = true; sendInit() }
      else if (message.type === 'open') {
        const url = widgetOpenUrl(message.path, window.location.origin)
        if (url && onInternalNav) onInternalNav(url)
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  })

  // Follow the shell's light and dark theme.
  useEffect(() => {
    if (typeof MutationObserver === 'undefined') return undefined
    const observer = new MutationObserver(() => {
      frameRef.current?.contentWindow?.postMessage({ type: 'theme', dark: isDark() }, '*')
    })
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    return () => observer.disconnect()
  }, [])

  const choose = next => {
    setSize(next)
    setResult(null)
    frameRef.current?.contentWindow?.postMessage({ type: 'size', size: next, box: WIDGET_PREVIEW_SIZES[next] }, '*')
  }
  const reset = () => {
    frameRef.current?.contentWindow?.postMessage({ type: 'reset' }, '*')
    if (spec?.data) live.refetch()
  }
  const add = async () => {
    setAdding(true)
    setResult(null)
    try {
      setResult(await addWidgetToHomeScreen(spec, shown, undefined, mintDataKey))
    } catch (error) {
      setResult({ error: error?.message || 'The phone could not add the widget.' })
    } finally {
      setAdding(false)
    }
  }

  if (widget.isLoading) {
    return <section className="md-widget-block" aria-busy="true"><p className="md-widget-block__note">Loading widget…</p></section>
  }
  if (widget.isError) {
    return <section className="md-widget-block"><p className="md-widget-block__note">This widget couldn't be loaded.</p></section>
  }
  if (!spec) {
    return <section className="md-widget-block"><p className="md-widget-block__note">The widget “{block.id}” is no longer saved.</p></section>
  }

  const box = WIDGET_PREVIEW_SIZES[shown]
  return (
    <section className="md-widget-block" aria-label={`Widget: ${spec.title}`}>
      <header className="md-widget-block__header">
        <div className="md-widget-block__titles">
          <strong>{spec.title}</strong>
          {spec.description ? <span>{spec.description}</span> : null}
        </div>
        {sizes.length > 1 ? (
          <div className="md-widget-block__sizes" role="radiogroup" aria-label="Widget size">
            {sizes.map(s => (
              <button key={s} type="button" role="radio" aria-checked={s === shown}
                className={s === shown ? 'is-selected' : ''} onClick={() => choose(s)}>{SIZE_LABELS[s]}</button>
            ))}
          </div>
        ) : <span className="md-widget-block__size">{SIZE_LABELS[shown]}</span>}
      </header>
      <div className="md-widget-block__stage">
        <iframe ref={frameRef} title={`${spec.title} preview`} sandbox="allow-scripts" src={`${BASE}${WIDGET_FRAME_PATH}`}
          style={{ width: box.width + 16, height: box.height + WIDGET_FRAME_CHROME }} />
      </div>
      <footer className="md-widget-block__footer">
        <button type="button" className="md-widget-block__secondary" onClick={reset}>Start over</button>
        {native ? (
          <button type="button" className="md-widget-block__primary" onClick={add} disabled={adding}>
            {adding ? 'Adding…' : 'Add to home screen'}
          </button>
        ) : (
          <span className="md-widget-block__hint">Open this chat in the Möbius Android app to add it to your home screen.</span>
        )}
      </footer>
      {result ? (
        <p className={`md-widget-block__result${result.error ? ' is-error' : ''}`} role="status">
          {result.error || ADD_MESSAGES[result] || 'Open this chat in the Möbius Android app to add it.'}
        </p>
      ) : null}
    </section>
  )
}
