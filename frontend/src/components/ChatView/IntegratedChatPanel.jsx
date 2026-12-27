/* IntegratedChatPanel is the one surface for reading a background chat (a
   helper's own chat, a provider subagent's conversation) beside the chat that
   started it. A wide host gives it a docked column; a narrow host, a phone
   included, gets a bottom sheet over that host alone. A row in the card above
   the composer instead raises it out of that card (`rise`), at any width: the
   row stays in view and closes it again. Either way the parent's transcript
   and composer keep their place, the preview is read-only, and "Open chat" is
   the separate way into the full conversation. The transcript itself is
   `children`. */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowUpRight, X } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import useIntegratedChatLayout from './hooks/useIntegratedChatLayout.js'
import useRiseFromFoot from './hooks/useRiseFromFoot.js'
import MsgContent from './MsgContent.jsx'
import { PeerTimelineContext } from './peerTimelineContext.js'
import { isPlainLeftClick } from './internalLink.js'
import './IntegratedChatPanel.css'

// A drag past this share of the sheet's height (or a quick flick) dismisses it.
const DISMISS_FRACTION = 0.25
const DISMISS_VELOCITY = 0.6 // px per ms
const SHEET_EXIT_MS = 200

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
    {earlier && <div className="integrated-chat__earlier">
      {/* A failed older page leaves what is loaded in place; it says so here
          and offers the same button again. */}
      {earlier.failed && !earlier.loading && <p role="status">Couldn’t load earlier messages.</p>}
      <button type="button" disabled={earlier.loading} onClick={earlier.onLoad}>
        {earlier.loading ? 'Loading…' : earlier.failed ? 'Try again' : 'Load earlier messages'}
      </button>
    </div>}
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

/* `host` is the chat pane it opens in, which `hostRef` also names; `opener`
   (a ref) is the row that opened it, which gets focus back on close. When that
   row has gone (a preview outlives its row), focus goes to `composerRef`, the
   chat's composer, except on a touch device or from a sheet, where that would
   raise a keyboard the reader never asked for. `openChat` is `{ href, onOpen }`.
   A `rise` preview is a disclosure of its row, not a dialog: it takes no focus
   and blocks nothing but the transcript it covers. The reader closing it calls
   `onDismiss`, whose owner answers with `closing`, which slides it away and then
   calls `onClose`; without `onDismiss` it does both itself. `closable` false
   drops its Close button while the row does that job and is in view; `enter` false skips the
   entrance when it replaces another risen preview. */
export default function IntegratedChatPanel({
  host, hostRef, composerRef, opener, title, status, openChat = null, onDismiss, onClose, children,
  contentKey, contentStart = 0, rise = false, closing = false, closable = true, enter = true,
}) {
  const hostLayout = useIntegratedChatLayout(host)
  const layout = rise ? 'rise' : hostLayout
  const sheet = layout === 'sheet'
  const slides = layout !== 'dock'
  const sheetRef = useRef(sheet)
  sheetRef.current = sheet
  const [leaving, setLeaving] = useState(false)
  const layerRef = useRef(null)
  const panelRef = useRef(null)
  const wellRef = useRef(null)
  const closeRef = useRef(null)
  const scrollRef = useRef(null)
  const titleId = useId()
  const onScroll = useTailFollow(scrollRef, contentKey, contentStart)

  // Going away, it stays where it stood.
  const covers = useRiseFromFoot(host, wellRef, rise && !closing, opener)

  // Over the row that opened it, focus moves on to Close, so it is never on
  // something out of sight; closing returns it (below).
  useEffect(() => {
    const row = opener?.current
    if (covers && row && document.activeElement === row
      && row.getBoundingClientRect().top < wellRef.current.getBoundingClientRect().bottom) closeRef.current?.focus({ preventScroll: true })
  }, [covers, opener])

  // A sheet or a risen preview slides away before it unmounts; a docked column simply closes.
  const slideAway = useCallback(() => {
    if (!slides || prefersReducedMotion()) { onClose(); return }
    setLeaving(true)
  }, [slides, onClose])
  useEffect(() => { if (closing) slideAway() }, [closing, slideAway])
  const requestClose = onDismiss || slideAway
  useEffect(() => {
    if (!leaving) return undefined
    const timer = setTimeout(onClose, SHEET_EXIT_MS)
    return () => clearTimeout(timer)
  }, [leaving, onClose])
  const drag = useSheetDrag(panelRef, slides, requestClose)

  // Docked, the parent chat stays fully usable. As a sheet the preview covers
  // its host, so only the host's own content goes inert: sibling workspace
  // panes are never reached. Crossing the width only swaps what it blocks, so
  // focus is neither recaptured nor restored.
  const shouldRestoreFocus = useCallback(() => {
    const row = opener?.current
    if (!row || row.isConnected) return true
    // Move only focus the preview held; the reader may have moved on elsewhere.
    const active = document.activeElement
    if (active && active !== document.body && active.isConnected && !layerRef.current?.contains(active)) return false
    if (!isTouchPrimary() && !sheetRef.current) composerRef?.current?.focus({ preventScroll: true })
    return false
  }, [opener, composerRef])
  useDialogFocus({ open: !rise, containerRef: layerRef, initialFocusRef: closeRef, restoreFocusRef: opener, shouldRestoreFocus,
    onClose: requestClose, modal: false, lockScroll: false, inertBoundaryRef: sheet ? hostRef : undefined })

  // Risen, focus stays where the reader had it, unless covered. Escape closes the preview from
  // inside it, its row, the message box, or with nothing focused; closing
  // returns only focus the preview held.
  useEffect(() => {
    if (!rise) return undefined
    const onKeyDown = event => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      const { target } = event
      if (target !== document.body && target !== opener?.current
        && !layerRef.current?.contains(target) && !composerRef?.current?.contains(target)) return
      event.preventDefault()
      requestClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [rise, opener, composerRef, requestClose])
  useLayoutEffect(() => {
    if (!rise) return undefined
    const layer = layerRef.current
    return () => {
      const active = document.activeElement
      if (!active || active === document.body || (active.isConnected && !layer?.contains(active))) return
      const row = opener?.current
      if (row?.isConnected) row.focus({ preventScroll: true })
      else if (!isTouchPrimary()) composerRef?.current?.focus({ preventScroll: true })
    }
  }, [rise, opener, composerRef])

  const layerClass = `integrated-chat-layer integrated-chat-layer--${layout}${leaving ? ' integrated-chat-layer--leaving' : ''}${enter ? '' : ' integrated-chat-layer--swapped'}`
  const placed = panel => rise ? <div ref={wellRef} className={`integrated-chat__well${covers ? ' integrated-chat__well--over' : ''}`}>{panel}</div> : panel
  return createPortal(
    <div ref={layerRef} className={layerClass}>
      {slides && <div className="integrated-chat__scrim" aria-hidden="true" onClick={requestClose} />}
      {/* Focusable but not a tab stop: a click on the transcript keeps focus
          inside, so Escape still closes this non-modal preview. */}
      {placed(<section ref={panelRef} className="integrated-chat" role="dialog" aria-labelledby={titleId} tabIndex={-1}>
        <div className="integrated-chat__top" {...drag}>
          {slides && <div className="integrated-chat__grabber" aria-hidden="true" />}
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
            {(closable || covers) && <button ref={closeRef} type="button" className="integrated-chat__close"
              aria-label="Close conversation preview" onClick={requestClose}><X width={18} height={18} /></button>}
          </header>
        </div>
        {/* Focusable so a click on the transcript keeps keyboard scrolling
            (arrows, Page Down, Space) on the element that scrolls. */}
        <div ref={scrollRef} className="integrated-chat__scroll" onScroll={onScroll}
          tabIndex={0} role="region" aria-label="Conversation transcript">
          {children}
        </div>
      </section>)}
    </div>,
    host,
  )
}
