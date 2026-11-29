/* One conversation preview per chat pane, owned above every helper list. A
   docked preview leaves the chat usable, so another helper row can be opened
   while one shows: opening it replaces the preview instead of stacking a
   second one. Regrouping, collapsing or finishing the row that opened it never
   closes what the reader is inspecting; only Close, Open chat or leaving this
   chat does. */
import { useCallback, useMemo, useRef, useState } from 'react'
import { HelperPanelContext } from './helperPanelContext.js'
import HelperChatPreview from './HelperChatPreview.jsx'
import SubagentChatPreview from './SubagentChatPreview.jsx'

const sameTarget = (a, b) => a.status === b.status && a.title === b.title

export default function HelperPanelHost({ chatId = null, hostRef, onInternalNav, children }) {
  // { target, opener, hostChatId } | null. `opener` is the row the reader
  // tapped, recorded at the tap: a preview replacing another mounts just after
  // the old one handed focus back to its own row.
  const [opened, setOpened] = useState(null)
  const chatIdRef = useRef(chatId)
  chatIdRef.current = chatId
  const open = useCallback((target, opener = null) => {
    if (target) setOpened({ target, opener: { current: opener }, hostChatId: chatIdRef.current })
  }, [])
  // A row knows its helper's live status; the open preview follows it but is
  // never reopened by it once the reader closed it.
  const sync = useCallback(target => {
    setOpened(current => {
      if (!target || current?.target.key !== target.key || sameTarget(current.target, target)) return current
      return { ...current, target: { ...current.target, status: target.status, title: target.title } }
    })
  }, [])
  const close = useCallback(() => setOpened(null), [])
  const value = useMemo(() => ({ open, sync }), [open, sync])
  // A preview belongs to the chat it was opened in: switching this view to
  // another chat closes it (and stops its reads) rather than reviving it later.
  if (opened && opened.hostChatId !== chatId) setOpened(null)
  const shown = opened?.hostChatId === chatId ? opened : null
  const Preview = shown?.target.kind === 'chat' ? HelperChatPreview : SubagentChatPreview
  return <HelperPanelContext.Provider value={value}>
    {children}
    {/* Keyed per helper: switching helpers starts a fresh preview, never the
        previous helper's transcript, read state or return target. */}
    {shown && <Preview key={shown.target.key} target={shown.target} hostRef={hostRef}
      opener={shown.opener} onClose={close} onInternalNav={onInternalNav} />}
  </HelperPanelContext.Provider>
}
