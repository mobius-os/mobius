/* A background chat the owner usually reads rather than continues (an update's
   repair chat, an app's resolver chat) in the integrated preview panel, opened
   in the pane that asked for it without navigating away. */
import { sharedBrowserShellHref } from '../../lib/sharedBrowserWorkspace.js'
import IntegratedChatPanel, { PreviewTranscript } from './IntegratedChatPanel.jsx'
import { useChatPreview } from './useChatPreview.js'

export default function BackgroundChatPreview({ chatId, hostRef, opener, fallbackTitle = 'Chat', onOpenChat, onClose }) {
  const conversation = useChatPreview(chatId)
  const data = conversation.data
  const detail = data?.detail
  const awaitingOwner = detail?.pending_question_id || detail?.owner_requests?.length
  const status = awaitingOwner ? 'Waiting for your answer'
    : detail?.running ? 'Working' : null
  const href = sharedBrowserShellHref(`/shell?chat=${encodeURIComponent(chatId)}`)

  return <IntegratedChatPanel host={hostRef.current} hostRef={hostRef} opener={opener}
    title={detail?.title || fallbackTitle} status={status}
    openChat={conversation.isUnavailable ? null : { href, onOpen: () => onOpenChat(chatId) }}
    onClose={onClose} contentKey={data} contentStart={data?.start}>
    {conversation.isUnavailable
      ? <p className="integrated-chat__notice">This chat is no longer available.</p>
      : <PreviewTranscript chatId={chatId} messages={data?.messages || []}
          pending={conversation.isPending} failed={conversation.isError} onRetry={conversation.refetch}
          earlier={conversation.hasNextPage
            ? { loading: conversation.isFetchingNextPage, failed: conversation.isEarlierError,
                onLoad: conversation.fetchNextPage } : null}
          lead={awaitingOwner ? <p className="integrated-chat__notice">Open chat to reply.</p> : null}
        />}
  </IntegratedChatPanel>
}
