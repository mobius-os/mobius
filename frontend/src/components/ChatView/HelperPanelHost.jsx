/* One conversation preview per chat pane, owned above every helper list. A
   docked preview leaves the chat usable, so another helper row can be opened
   while one shows: opening it replaces the preview instead of stacking a
   second one. Regrouping, collapsing or finishing the row that opened it never
   closes what the reader is inspecting; only Close, Open chat or leaving this
   chat does. */
import { useCallback, useMemo, useRef, useState } from 'react'
import { HelperPanelContext, subagentPreviewTarget } from './helperPanelContext.js'
import HelperChatPreview from './HelperChatPreview.jsx'
import SubagentChatPreview from './SubagentChatPreview.jsx'

const sameTarget = (a, b) => a.status === b.status && a.title === b.title

// An embedded chat's session may read only its own chat, so it previews a
// helper's chat through the conversation its parent recorded, as before.
const viewableTarget = (target, embedded) => embedded && target?.kind === 'chat'
  ? subagentPreviewTarget({ chatId: target.parentChatId, taskId: target.taskId, title: target.title,
    status: target.status })
  : target

export default function HelperPanelHost({
  chatId = null, hostRef, composerRef, embedded = false, onInternalNav, children,
}) {
  // { target, opener, hostChatId, rowReports } | null. `opener` is the row the
  // reader tapped, recorded at the tap: a preview replacing another mounts just
  // after the old one handed focus back to its own row. `rowReports` counts the
  // row reports since: a row coming back or changing makes a preview that
  // stopped reading a settled helper look again.
  const [opened, setOpened] = useState(null)
  const chatIdRef = useRef(chatId)
  chatIdRef.current = chatId
  const open = useCallback((row, opener = null) => {
    const target = viewableTarget(row, embedded)
    if (target) setOpened({ target, opener: { current: opener }, hostChatId: chatIdRef.current, rowReports: 0 })
  }, [embedded])
  // A row knows its helper's live status; the open preview follows it but is
  // never reopened by it once the reader closed it.
  const sync = useCallback(row => {
    const target = viewableTarget(row, embedded)
    setOpened(current => {
      if (!target || current?.target.key !== target.key) return current
      const next = sameTarget(current.target, target)
        ? current.target : { ...current.target, status: target.status, title: target.title }
      return { ...current, target: next, rowReports: current.rowReports + 1 }
    })
  }, [embedded])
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
    {shown && <Preview key={shown.target.key} target={shown.target} rowReports={shown.rowReports}
      hostRef={hostRef} composerRef={composerRef}
      opener={shown.opener} onClose={close} onInternalNav={onInternalNav} />}
  </HelperPanelContext.Provider>
}
