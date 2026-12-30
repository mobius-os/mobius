import { lazy } from 'react'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'
import { selectedChatModel } from './modelSelectionPolicy.js'

// Inspectors and side panels that open only on request stay off the startup
// path and load on first open, each inside its own LazySurface.
const AgentContextInspector = lazy(() => import('./AgentContextInspector.jsx'))
const ContextPanel = lazy(() => import('./ContextPanel.jsx'))
const ChatSummaryViewer = lazy(() => import('./ChatSummaryViewer.jsx'))
const ChatDiffViewer = lazy(() => import('./ChatDiffViewer.jsx'))
const ChatUsageInspector = lazy(() => import('./ChatUsageInspector.jsx'))
const ChatNetworkInspector = lazy(() => import('./ChatNetworkInspector.jsx'))
const ChatShareSheet = lazy(() => import('../ChatShare/ChatShareSheet.jsx'))

/**
 * The panels a chat opens on request, over its transcript. `panels` says which
 * are open (useChatPanels). An embedded chat never shows the owner-only ones:
 * they read the system prompt, other chats and connected agents.
 */
export default function ChatPanels({
  panels: { open, hide }, chatId, chatInfo, chatTitle = '', embedded, canReadUsage, started,
  liveContext, onCompact, diffEntries, changesReturnFocusRef,
}) {
  return (
    <>
      {!embedded && open.inspector && (
        <LazySurface key={chatId} label="agent-context-inspector" onDismiss={() => hide('inspector')}>
          <AgentContextInspector
            chatId={chatId}
            onClose={() => hide('inspector')}
          />
        </LazySurface>
      )}
      {open.context && (
        <LazySurface key={chatId} label="context-panel" onDismiss={() => hide('context')}>
          <ContextPanel
            chatId={chatId}
            started={started}
            provider={chatInfo?.provider}
            providerSessionId={chatInfo?.session_id}
            model={selectedChatModel(chatInfo)}
            liveContext={liveContext}
            onClose={() => hide('context')}
            onCompact={() => {
              hide('context')
              onCompact()
            }}
          />
        </LazySurface>
      )}
      {!embedded && open.summary && (
        <LazySurface key={chatId} label="chat-summary-viewer" onDismiss={() => hide('summary')}>
          <ChatSummaryViewer
            chatId={chatId}
            onClose={() => hide('summary')}
          />
        </LazySurface>
      )}
      {!embedded && open.changes && (
        <LazySurface key={chatId} label="chat-diff-viewer" onDismiss={() => hide('changes')}>
          <ChatDiffViewer
            chatId={chatId}
            initialEntries={diffEntries}
            onClose={() => hide('changes')}
            returnFocusRef={changesReturnFocusRef}
          />
        </LazySurface>
      )}
      {!embedded && open.network && (
        <LazySurface key={chatId} label="chat-network-inspector" onDismiss={() => hide('network')}>
          <ChatNetworkInspector chatId={chatId} onClose={() => hide('network')} />
        </LazySurface>
      )}
      {!embedded && open.sharing && (
        <LazySurface key={chatId} label="chat-share-sheet" onDismiss={() => hide('sharing')}>
          <ChatShareSheet
            chatId={chatId}
            chatTitle={chatTitle}
            onClose={() => hide('sharing')}
          />
        </LazySurface>
      )}
      {canReadUsage && open.usage && (
        <LazySurface key={chatId} label="chat-usage-inspector" onDismiss={() => hide('usage')}>
          <ChatUsageInspector
            chatId={chatId}
            onClose={() => hide('usage')}
          />
        </LazySurface>
      )}
    </>
  )
}
