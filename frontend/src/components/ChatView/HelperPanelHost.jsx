/* One conversation preview per chat pane, owned above every helper list. A
   docked preview leaves the chat usable, so another helper row can be opened
   while one shows: opening it replaces the preview instead of stacking a
   second one. Regrouping, collapsing or finishing the row that opened it never
   closes what the reader is inspecting; only Close, Open chat or leaving this
   chat does. */
import { useCallback, useMemo, useState } from 'react'
import { HelperPanelContext, subagentPreviewTarget } from './helperPanelContext.js'
import HelperPreview from './HelperPreview.jsx'

// An embedded chat's session may read only its own chat, so it previews a
// helper's chat through the conversation its parent recorded, as before.
const viewableTarget = (target, embedded) => embedded && target?.kind === 'chat'
  ? subagentPreviewTarget({ chatId: target.parentChatId, taskId: target.taskId, title: target.title,
    status: target.status })
  : target

export default function HelperPanelHost({
  chatId = null, hostRef, composerRef, embedded = false, onInternalNav, children,
}) {
  // { target, opener, host, hostChatId } | null. `opener` is the row the reader
  // tapped, recorded at the tap: a preview replacing another mounts just after
  // the old one handed focus back to its own row. `host` is the chat pane.
  const [opened, setOpened] = useState(null)
  const open = useCallback((row, opener = null) => {
    const target = viewableTarget(row, embedded)
    if (target) setOpened({ target, opener: { current: opener }, host: hostRef.current, hostChatId: chatId })
  }, [embedded, hostRef, chatId])
  const close = useCallback(() => setOpened(null), [])
  const value = useMemo(() => ({ open }), [open])
  // A preview belongs to the chat it was opened in: switching this view to
  // another chat closes it (and stops its reads) rather than reviving it later.
  if (opened && opened.hostChatId !== chatId) setOpened(null)
  const shown = opened?.hostChatId === chatId ? opened : null
  return <HelperPanelContext.Provider value={value}>
    {children}
    {/* Keyed per helper: switching helpers starts a fresh preview, never the
        previous helper's transcript, read state or return target. */}
    {shown && <HelperPreview key={shown.target.key} target={shown.target} embedded={embedded}
      host={shown.host} hostRef={hostRef} composerRef={composerRef}
      opener={shown.opener} onClose={close} onInternalNav={onInternalNav} />}
  </HelperPanelContext.Provider>
}
