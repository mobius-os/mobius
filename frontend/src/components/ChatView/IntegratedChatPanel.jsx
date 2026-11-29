/* IntegratedChatPanel is the one surface for reading a background chat (a
   helper's own chat, a provider subagent's conversation) beside the chat that
   started it. A wide host gives it a docked column; a narrow host, a phone
   included, gets a bottom sheet over that host alone. Either way the parent's
   transcript and composer keep their place, the preview is read-only, and
   "Open chat" is the separate way into the full conversation. The transcript
   itself is `children`. */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowUpRight, X } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import MsgContent from './MsgContent.jsx'
import { PeerTimelineContext } from './peerTimelineContext.js'
import { isPlainLeftClick } from './internalLink.js'
import './IntegratedChatPanel.css'

// Measured on the host, not the window: a wide desktop can still hold a narrow
// workspace pane, which reads better as a sheet than as two cramped columns.
export const DOCK_MIN_HOST_WIDTH = 1000
// A drag past this share of the sheet's height (or a quick flick) dismisses it.
const DISMISS_FRACTION = 0.25
const DISMISS_VELOCITY = 0.6 // px per ms
const SHEET_EXIT_MS = 200

export function integratedChatLayout(hostWidth) {
  return hostWidth >= DOCK_MIN_HOST_WIDTH ? 'dock' : 'sheet'
}

function useHostLayout(hostRef) {
  const [layout, setLayout] = useState(() => integratedChatLayout(hostRef.current?.clientWidth || 0))
  useLayoutEffect(() => {
    const host = hostRef.current
    if (!host || typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(() => setLayout(integratedChatLayout(host.clientWidth)))
    observer.observe(host)
    return () => observer.disconnect()
  }, [hostRef])
  return layout
}

function prefersReducedMotion() {
  return typeof window !== 'undefined' && !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
}

// Follow the newest message unless the reader scrolled up; when older history
// is prepended (`contentStart` decreases), keep the reader's place instead.
function useTailFollow(scrollRef, contentKey, contentStart) {
  const followRef = useRef(true)
  const previousRef = useRef(null)
  useLayoutEffect(() => {
    const scroll = scrollRef.current
    if (!scroll) return
    const previous = previousRef.current
    if (previous && contentStart < previous.start) {
      scroll.scrollTop += scroll.scrollHeight - previous.height
    } else if (followRef.current) {
      scroll.scrollTop = scroll.scrollHeight
    }
    previousRef.current = { start: contentStart, height: scroll.scrollHeight }
  }, [scrollRef, contentKey, contentStart])
  return useCallback(event => {
    const node = event.currentTarget
    followRef.current = node.scrollHeight - node.scrollTop - node.clientHeight < 48
  }, [])
}

// The sheet follows a downward drag on its grabber or header and either
// settles back or dismisses. Styles are written directly so a drag never
// re-renders the transcript.
function useSheetDrag(sheetRef, enabled, onDismiss) {
  const dragRef = useRef(null)
  const reset = () => {
    const sheet = sheetRef.current
    if (sheet) { sheet.style.transform = ''; sheet.style.transition = '' }
    dragRef.current = null
  }
  return {
    onPointerDown(event) {
      if (!enabled || event.button !== 0 || event.target.closest('a, button')) return
      dragRef.current = { y: event.clientY, t: event.timeStamp, dy: 0 }
      event.currentTarget.setPointerCapture?.(event.pointerId)
    },
    onPointerMove(event) {
      const drag = dragRef.current
      const sheet = sheetRef.current
      if (!drag || !sheet) return
      drag.dy = Math.max(0, event.clientY - drag.y)
      sheet.style.transition = 'none'
      sheet.style.transform = `translateY(${drag.dy}px)`
    },
    onPointerUp(event) {
      const drag = dragRef.current
      const sheet = sheetRef.current
      if (!drag || !sheet) return
      const velocity = drag.dy / Math.max(1, event.timeStamp - drag.t)
      if (drag.dy > sheet.offsetHeight * DISMISS_FRACTION || (drag.dy > 24 && velocity > DISMISS_VELOCITY)) {
        // Continue from where the finger let go rather than snapping back first.
        dragRef.current = null
        sheet.style.transition = ''
        sheet.style.transform = 'translateY(100%)'
        onDismiss()
      } else reset()
    },
    onPointerCancel: reset,
  }
}

/* The panel's read-only body: the ordinary message renderer over a window of
   messages, with its loading, failure, earlier-history and empty states. No
   answer, resume or send handlers are passed, so nothing here acts. `lead`
   sits above the messages. */
export function PreviewTranscript({
  chatId, messages, pending = false, failed = false, onRetry, earlier = null, emptyText = 'No messages yet.',
  lead = null, onInternalNav,
}) {
  const shown = messages.filter(msg => !msg.hidden)
  return <>
    {pending && <p className="integrated-chat__notice" role="status">Loading conversation…</p>}
    {failed && <div className="integrated-chat__notice integrated-chat__notice--error" role="alert">
      <p>Could not load this conversation.</p>
      {onRetry && <button type="button" onClick={onRetry}>Try again</button>}
    </div>}
    {earlier && <button type="button" className="integrated-chat__earlier"
      disabled={earlier.loading} onClick={earlier.onLoad}>
      {earlier.loading ? 'Loading…' : 'Load earlier messages'}
    </button>}
    {lead}
    {!pending && !failed && !shown.length && <p className="integrated-chat__notice">{emptyText}</p>}
    <PeerTimelineContext.Provider value={null}>
      <ul className="chat__list">
        {shown.map((msg, index) => {
          const key = msg.cid || msg.id || msg.ts || String(index)
          return <li key={key} className={`chat__msg chat__msg--${msg.role}`}>
            <MsgContent msg={msg} chatId={chatId} messageKey={key} onInternalNav={onInternalNav} />
          </li>
        })}
      </ul>
    </PeerTimelineContext.Provider>
  </>
}

/* `hostRef` is the chat pane it opens in; `opener` (a ref) is the row that
   opened it, which gets focus back on close. `openChat` is `{ href, onOpen }`. */
export default function IntegratedChatPanel({
  hostRef, opener, title, status, openChat = null, onClose, children,
  contentKey, contentStart = 0,
}) {
  const layout = useHostLayout(hostRef)
  const sheet = layout === 'sheet'
  const [leaving, setLeaving] = useState(false)
  const layerRef = useRef(null)
  const panelRef = useRef(null)
  const closeRef = useRef(null)
  const scrollRef = useRef(null)
  const titleId = useId()
  const onScroll = useTailFollow(scrollRef, contentKey, contentStart)

  // A sheet slides away before it unmounts; a docked column simply closes.
  const requestClose = useCallback(() => {
    if (!sheet || prefersReducedMotion()) { onClose(); return }
    setLeaving(true)
  }, [sheet, onClose])
  useEffect(() => {
    if (!leaving) return undefined
    const timer = setTimeout(onClose, SHEET_EXIT_MS)
    return () => clearTimeout(timer)
  }, [leaving, onClose])
  const drag = useSheetDrag(panelRef, sheet, requestClose)

  // Docked, the parent chat stays fully usable. As a sheet the preview covers
  // its host, so only the host's own content goes inert: sibling workspace
  // panes are never reached. Crossing the width only swaps what it blocks, so
  // focus is neither recaptured nor restored.
  useDialogFocus({ containerRef: layerRef, initialFocusRef: closeRef, restoreFocusRef: opener, onClose: requestClose,
    modal: false, lockScroll: false, inertBoundaryRef: sheet ? hostRef : undefined })

  const host = hostRef?.current
  if (!host) return null
  const layerClass = `integrated-chat-layer integrated-chat-layer--${layout}${leaving ? ' integrated-chat-layer--leaving' : ''}`
  return createPortal(
    <div ref={layerRef} className={layerClass}>
      {sheet && <div className="integrated-chat__scrim" aria-hidden="true" onClick={requestClose} />}
      {/* Focusable but not a tab stop: a click on the transcript keeps focus
          inside, so Escape still closes this non-modal preview. */}
      <section ref={panelRef} className="integrated-chat" role="dialog" aria-labelledby={titleId} tabIndex={-1}>
        <div className="integrated-chat__top" {...drag}>
          {sheet && <div className="integrated-chat__grabber" aria-hidden="true" />}
          <header className="integrated-chat__header">
            <div className="integrated-chat__heading">
              <h2 id={titleId} title={title}>{title}</h2>
              {status && <p aria-live="polite">{status}</p>}
            </div>
            {openChat && <a href={openChat.href} className="integrated-chat__open" onClick={event => {
              if (!isPlainLeftClick(event) || !openChat.onOpen) return
              event.preventDefault()
              onClose()
              openChat.onOpen()
            }}>Open chat <ArrowUpRight width={14} height={14} aria-hidden="true" /></a>}
            <button ref={closeRef} type="button" className="integrated-chat__close"
              aria-label="Close conversation preview" onClick={requestClose}><X width={18} height={18} /></button>
          </header>
        </div>
        {/* Focusable so a click on the transcript keeps keyboard scrolling
            (arrows, Page Down, Space) on the element that scrolls. */}
        <div ref={scrollRef} className="integrated-chat__scroll" onScroll={onScroll}
          tabIndex={0} role="region" aria-label="Conversation transcript">
          {children}
        </div>
      </section>
    </div>,
    host,
  )
}
