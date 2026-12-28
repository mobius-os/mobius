/* One conversation preview per chat pane, owned above every helper list. A
   docked preview leaves the chat usable, so another helper row can be opened
   while one shows: opening it replaces the preview instead of stacking a
   second one. The row it rose from above the composer also closes it. Regrouping or
   finishing the row that opened it never closes what the reader is inspecting;
   only that row, its folding list, Close, Open chat or leaving this chat does. */
import { lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { HelperPanelContext, subagentPreviewTarget } from './helperPanelContext.js'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'

// The panel is not part of a chat's first paint: its code downloads once the
// chat is idle, so a tap on a row finds it there. Once here it is handed to
// lazy() without a promise, which would paint a frame of the fallback first.
let loadedPreview = null
export const loadHelperPreview = () => import('./HelperPreview.jsx').then(module => (loadedPreview = module))
const HelperPreview = lazy(() => (loadedPreview ? { then: ready => ready(loadedPreview) } : loadHelperPreview()))
const whenIdle = globalThis.requestIdleCallback ?? (callback => setTimeout(callback, 500))
// The opened state once it is let go: it slides away, or was never on screen.
const leaving = opened => (loadedPreview ? { ...opened, closing: true } : null)

// An embedded chat's session may read only its own chat, so it previews a
// helper's chat through the conversation its parent recorded, as before.
const viewableTarget = (target, embedded) => embedded && target?.kind === 'chat'
  ? subagentPreviewTarget({ chatId: target.parentChatId, taskId: target.taskId, title: target.title,
    status: target.status })
  : target

export default function HelperPanelHost({
  chatId = null, hidden = false, hostRef, composerRef, embedded = false, onInternalNav, children,
}) {
  // { id, target, opener, host, hostChatId, rise, enter, closing } | null.
  // `opener` is the row the reader tapped, recorded at the tap: a preview
  // replacing another mounts just after the old one handed focus back to its own
  // row. `host` is the chat pane. `closing` lets it slide away first, and a tap
  // meanwhile opens it afresh.
  const [opened, setOpened] = useState(null)
  const lastId = useRef(0)
  // A failed early download is asked for again, and reported, by the tap.
  useEffect(() => { whenIdle(() => { loadHelperPreview().catch(() => {}) }) }, [])
  const open = useCallback((row, opener = null, { rise = false } = {}) => {
    const target = viewableTarget(row, embedded)
    if (!target) return
    const id = ++lastId.current
    const host = hostRef.current
    // Focus inside the preview this one replaces moves on to the new row.
    if (rise && document.activeElement?.closest?.('.integrated-chat')) opener?.focus({ preventScroll: true })
    setOpened(current => {
      const standing = current && current.hostChatId === chatId && !current.closing ? current : null
      if (standing?.target.key === target.key) return rise ? leaving(standing) : standing
      return { id, target, opener: { current: opener }, host, hostChatId: chatId, rise,
        enter: !(rise && standing?.rise), closing: false }
    })
  }, [embedded, hostRef, chatId])
  const close = useCallback(() => setOpened(null), [])
  const dismiss = useCallback(() => {
    setOpened(current => current && { ...current, closing: true })
  }, [])
  const collapse = useCallback(() => {
    setOpened(current => current?.rise ? leaving(current) : current)
  }, [])
  const [heldRows, setHeldRows] = useState(0)
  const holdRow = useCallback(() => {
    setHeldRows(count => count + 1)
    return () => setHeldRows(count => count - 1)
  }, [])
  const openKey = opened && opened.hostChatId === chatId && !opened.closing ? opened.target.key : null
  const value = useMemo(() => ({
    open, collapse, holdRow,
    isOpen: row => openKey !== null && viewableTarget(row, embedded)?.key === openKey,
  }), [open, collapse, holdRow, openKey, embedded])
  // A preview belongs to the chat it was opened in: switching this view to
  // another chat, or taking the chat off screen, closes it (and stops its
  // reads) rather than reviving it later.
  if (opened && (hidden || opened.hostChatId !== chatId)) setOpened(null)
  const shown = opened?.hostChatId === chatId ? opened : null
  return <HelperPanelContext.Provider value={value}>
    {children}
    {/* Keyed per opening: switching helpers starts a fresh preview, never the
        previous helper's transcript, read state or return target. */}
    {shown && <LazySurface label="helper-preview" onDismiss={close}><HelperPreview key={shown.id} target={shown.target} embedded={embedded}
      host={shown.host} hostRef={hostRef} composerRef={composerRef}
      opener={shown.opener} rise={shown.rise} enter={shown.enter} closing={shown.closing}
      closable={!shown.rise || !(heldRows || shown.closing)} onDismiss={dismiss} onClose={close} onInternalNav={onInternalNav} /></LazySurface>}
  </HelperPanelContext.Provider>
}
