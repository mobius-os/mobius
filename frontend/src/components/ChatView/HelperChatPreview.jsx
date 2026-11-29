/* A Möbius helper's own chat in the integrated preview panel: the chat's
   messages through the ordinary renderer, its engine and status, and Open
   chat. Older history loads on request; the tail refreshes while it runs. */
import { useChatPreview } from './useChatPreview.js'
import IntegratedChatPanel, { PreviewTranscript } from './IntegratedChatPanel.jsx'
import { helperEngine } from './HelperResultCard.jsx'
import { helperPresentation } from './workingHelper.js'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'

export default function HelperChatPreview({ target, hostRef, opener, onClose, onInternalNav }) {
  const { chatId, title } = target
  const conversation = useChatPreview(chatId)
  const data = conversation.data
  const registry = catalogProviders(modelQueries.registry.useQuery().data)
  const engine = target.provider
    ? helperEngine({ provider: target.provider, model: target.model || '' }, registry) : null
  // The rows that opened it keep `target.status` current while they show it;
  // the chat's own run state covers a helper resumed after they left.
  const status = data?.detail?.running ? 'running' : target.status
  const href = `/shell?chat=${encodeURIComponent(chatId)}`
  const open = onInternalNav ? () => onInternalNav(new URL(href, window.location.origin)) : null

  return <IntegratedChatPanel hostRef={hostRef} opener={opener} title={title}
    status={[engine, status && helperPresentation(status).label].filter(Boolean).join(' · ')}
    openChat={{ href, onOpen: open }} onClose={onClose}
    contentKey={data} contentStart={data?.start}>
    <PreviewTranscript chatId={chatId} messages={data?.messages || []} onInternalNav={onInternalNav}
      pending={conversation.isPending} failed={conversation.isError} onRetry={conversation.refetch}
      earlier={conversation.hasNextPage
        ? { loading: conversation.isFetchingNextPage, onLoad: conversation.fetchNextPage } : null} />
  </IntegratedChatPanel>
}
