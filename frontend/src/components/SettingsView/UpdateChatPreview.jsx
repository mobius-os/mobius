/* Read an update's repair chat in its Settings pane without navigating away. */
import { BASE } from '../../api/client.js'
import { useEffect } from 'react'
import { repairChatHref } from '../../lib/errorRecovery.js'
import IntegratedChatPanel, { PreviewTranscript } from '../ChatView/IntegratedChatPanel.jsx'
import { useChatPreview } from '../ChatView/useChatPreview.js'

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
      : <PreviewTranscript chatId={chatId} messages={data?.messages || []}
          pending={conversation.isPending} failed={conversation.isError} onRetry={conversation.refetch}
          earlier={conversation.hasNextPage
            ? { loading: conversation.isFetchingNextPage, failed: conversation.isEarlierError,
                onLoad: conversation.fetchNextPage } : null}
          lead={awaitingOwner ? <p className="integrated-chat__notice">Open chat to reply.</p> : null}
        />}
  </IntegratedChatPanel>
}
