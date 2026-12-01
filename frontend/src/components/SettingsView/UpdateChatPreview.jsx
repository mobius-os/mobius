/* Read an update's repair chat in its Settings pane without navigating away. */
import { useEffect, useMemo } from 'react'
import { BASE } from '../../api/client.js'
import { repairChatHref } from '../../lib/errorRecovery.js'
import IntegratedChatPanel from '../ChatView/IntegratedChatPanel.jsx'
import { StandardMarkdown } from '../ChatView/markdown/BlockRenderer.jsx'
import { stripAugmentation } from '../ChatView/msgText.js'
import { useChatPreview } from '../ChatView/useChatPreview.js'

function readableMessage(message, index) {
  if (message.hidden || !['user', 'assistant'].includes(message.role)) return []
  const parts = message.blocks?.length
    ? message.blocks.filter(block => block?.type === 'text').map(block => block.content)
    : [message.content]
  const owner = message.role === 'user'
  const text = parts.filter(part => typeof part === 'string').map(part => owner ? stripAugmentation(part) : part)
    .filter(part => part.trim())
  return text.length ? [{ key: message.cid || message.id || index, role: message.role, owner, text }] : []
}

// Use the ordinary Markdown renderer without enabling app blocks. The full
// chat owns app actions, cards, and tool details; a preview never mounts them.
function UpdateTranscript({ conversation, awaitingOwner }) {
  const messages = conversation.data?.messages
  const readable = useMemo(() => (messages || []).flatMap(readableMessage), [messages])
  return <>
    {conversation.isPending && <p className="integrated-chat__notice" role="status">Loading conversation…</p>}
    {conversation.isError && <div className="integrated-chat__notice integrated-chat__notice--error" role="alert">
      <p>Could not load this conversation.</p>
      <button type="button" onClick={conversation.refetch}>Try again</button>
    </div>}
    {conversation.hasNextPage && <div className="integrated-chat__earlier">
      {conversation.isEarlierError && !conversation.isFetchingNextPage && <p role="status">Couldn’t load earlier messages.</p>}
      <button type="button" disabled={conversation.isFetchingNextPage} onClick={conversation.fetchNextPage}>
        {conversation.isFetchingNextPage ? 'Loading…' : conversation.isEarlierError ? 'Try again' : 'Load earlier messages'}
      </button>
    </div>}
    {awaitingOwner && <p className="integrated-chat__notice">Open chat to reply.</p>}
    {readable.length > 0
      ? <ul className="chat__list">{readable.map(({ key, role, owner, text }) =>
        <li key={key} className={`chat__msg chat__msg--${role}`}>
          {text.map((part, i) => <div key={i} className={`chat__text chat__text--${role}`}>
            <StandardMarkdown text={part} writtenByOwner={owner} literalTags={owner} allowAppBlocks={false} />
          </div>)}
        </li>)}</ul>
      : !conversation.isPending && !conversation.isError && <p className="integrated-chat__notice">No text messages yet.</p>}
  </>
}

export default function UpdateChatPreview({ chatId, hostRef, opener, onOpenChat, onClose, onUnavailable }) {
  const conversation = useChatPreview(chatId)
  useEffect(() => {
    if (conversation.isUnavailable) onUnavailable?.(chatId)
  }, [chatId, conversation.isUnavailable, onUnavailable])
  const data = conversation.data
  const detail = data?.detail
  const awaitingOwner = detail?.pending_question_id || detail?.handoff?.kind === 'owner_input'
  const status = awaitingOwner ? 'Waiting for your answer'
    : detail?.running ? 'Working' : null
  const href = repairChatHref(chatId, BASE)

  return <IntegratedChatPanel host={hostRef.current} hostRef={hostRef} opener={opener}
    title={detail?.title || 'Finishing the update'} status={status}
    openChat={conversation.isUnavailable ? null : { href, onOpen: () => onOpenChat(chatId) }}
    onClose={onClose} contentKey={data} contentStart={data?.start}>
    {conversation.isUnavailable
      ? <p className="integrated-chat__notice">This update chat is no longer available.</p>
      : <UpdateTranscript conversation={conversation} awaitingOwner={awaitingOwner} />}
  </IntegratedChatPanel>
}
