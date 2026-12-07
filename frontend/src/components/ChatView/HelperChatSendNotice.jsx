/* The composer's send-failure notice, with a way back to the parent when a helper's chat refuses the send. */
import { openInternalLink } from './internalLink.js'
import {
  HELPER_CHAT_SEND_LINK_TEXT,
  helperChatSendMessage,
  isHelperChatSendFailure,
  sendFailureMessage,
} from './sendFailure.js'

/** The words "parent chat", linked to the chat that owns this helper. */
export function ParentChatLink({ parentChatId, onInternalNav }) {
  const href = `/shell?chat=${encodeURIComponent(parentChatId)}`
  return (
    <a
      className="chat__offline-note-link"
      href={href}
      onClick={event => openInternalLink(event, href, onInternalNav)}
    >{HELPER_CHAT_SEND_LINK_TEXT}</a>
  )
}

/** The refusal's own words, with its first "parent chat" linked. */
function HelperChatSendNotice({ message, parentChatId, onInternalNav }) {
  const at = message.indexOf(HELPER_CHAT_SEND_LINK_TEXT)
  return <>
    {message.slice(0, at)}
    <ParentChatLink parentChatId={parentChatId} onInternalNav={onInternalNav} />
    {message.slice(at + HELPER_CHAT_SEND_LINK_TEXT.length)}
  </>
}

/** What the composer says after a refused send: plain copy, or a linked notice. */
export function sendFailureNotice(error, { online = true, onInternalNav } = {}) {
  if (isHelperChatSendFailure(error) && error.parentChatId) {
    return (
      <HelperChatSendNotice
        message={helperChatSendMessage(error)}
        parentChatId={error.parentChatId}
        onInternalNav={onInternalNav}
      />
    )
  }
  return sendFailureMessage(error, { online })
}
