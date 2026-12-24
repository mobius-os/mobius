/* Helper rows ask the chat's one conversation preview (HelperPanelHost) to show their helper. */
import { createContext, useContext } from 'react'
import { helperTitle } from './helperTitle.js'

// Null outside a HelperPanelHost, else:
//   open(target, opener, { rise })  shows a helper, or closes it when it is the
//     one already shown; `rise` grows it out of the card above the composer.
//   isOpen(target)  whether that helper is the one shown.
//   collapse()      closes a risen preview, as its list folds.
//   holdRow()       the shown helper's row is on screen to close it; returns its release.
export const HelperPanelContext = createContext(null)

export function useHelperPanel() {
  return useContext(HelperPanelContext)
}

/* What a helper row previews. A Möbius helper with its own chat previews that
   chat; any other helper (a provider Task/Agent subagent, or a delegation row
   that does not name its chat) previews the conversation its parent chat
   recorded for it. `key` names one preview: the same key keeps it mounted. A
   chat target keeps its parent and delegation, so a session that may not read
   the helper's chat can still preview it through its parent. */
export function helperPreviewTarget(helper, chatId) {
  if (helper?.child_chat_id) {
    return { kind: 'chat', key: `chat:${helper.child_chat_id}`, chatId: String(helper.child_chat_id),
      parentChatId: chatId || null, taskId: helper.delegation_id || null,
      title: helperTitle(helper), status: helper.status || null, provider: helper.provider || null,
      model: helper.model || null }
  }
  return subagentPreviewTarget({ chatId, taskId: helper?.delegation_id, title: helperTitle(helper),
    status: helper?.status })
}

export function subagentPreviewTarget({ chatId, taskId, title, status }) {
  if (!chatId || !taskId) return null
  return { kind: 'subagent', key: `subagent:${chatId}:${taskId}`, chatId, taskId, title,
    status: status || null }
}
