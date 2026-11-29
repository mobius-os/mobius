/* A Möbius helper's own chat in the integrated preview panel: the chat's
   messages through the ordinary renderer, its engine and status, and Open
   chat. Older history loads on request; the tail refreshes while it runs. */
import { useChatPreview } from './useChatPreview.js'
import IntegratedChatPanel, { PreviewTranscript } from './IntegratedChatPanel.jsx'
import { helperEngine } from './HelperResultCard.jsx'
import { helperPresentation } from './workingHelper.js'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'

export default function HelperChatPreview({
  target, rowReports = 0, hostRef, composerRef, opener, onClose, onInternalNav,
}) {
  const { chatId, title } = target
  // A helper row reporting again (it came back, or its status changed)
  // refreshes the read at once, settled or not.
  const conversation = useChatPreview(chatId, { wake: rowReports })
  const data = conversation.data
  const registry = catalogProviders(modelQueries.registry.useQuery().data)
  const engine = target.provider
    ? helperEngine({ provider: target.provider, model: target.model || '' }, registry) : null
  // The helper chat's detail carries its delegation status, the one the
  // parent's helper read reports, so the preview learns how the helper ended
  // after the rows that opened it are gone. Until it loads, the row's status.
  const status = data?.detail?.helper_status || (data?.detail?.running ? 'running' : target.status)
  const href = `/shell?chat=${encodeURIComponent(chatId)}`
  const open = onInternalNav ? () => onInternalNav(new URL(href, window.location.origin)) : null

  return <IntegratedChatPanel hostRef={hostRef} composerRef={composerRef} opener={opener} title={title}
    status={[engine, status && helperPresentation(status).label].filter(Boolean).join(' · ')}
    openChat={conversation.isUnavailable ? null : { href, onOpen: open }} onClose={onClose}
    contentKey={data} contentStart={data?.start}>
    {conversation.isUnavailable
      ? <p className="integrated-chat__notice">This helper’s chat isn’t available. It may have been deleted.</p>
      : <PreviewTranscript chatId={chatId} messages={data?.messages || []} onInternalNav={onInternalNav}
          pending={conversation.isPending} failed={conversation.isError} onRetry={conversation.refetch}
          earlier={conversation.hasNextPage
            ? { loading: conversation.isFetchingNextPage, failed: conversation.isEarlierError,
              onLoad: conversation.fetchNextPage } : null} />}
  </IntegratedChatPanel>
}
