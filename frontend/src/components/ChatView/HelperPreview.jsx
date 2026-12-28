/* One helper's conversation in the integrated preview panel: its messages
   through the ordinary renderer, its engine and status, and Open chat when it
   has a chat of its own. Two sources feed it. A Möbius helper with its own
   chat reads that chat, with older history on request; any other helper (a
   provider Task/Agent subagent, or a helper an embedded session reads) reads
   the conversation its parent chat recorded for it. */
import { useEffect, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { useChatPreview } from './useChatPreview.js'
import IntegratedChatPanel, { PreviewTranscript } from './IntegratedChatPanel.jsx'
import { helperEngine } from './HelperResultCard.jsx'
import { helperPresentation, isTerminalHelperStatus } from './workingHelper.js'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'

// A recorded conversation is read again while its helper is unfinished.
const RECORDED_REFRESH_MS = 3000

/* The helper-conversation read returns provider blocks: `{role, content}`
   text and `{type: 'tool', …}` steps. Group them the way a chat stores turns,
   a task as a user message and each run of steps and text as one assistant
   message, so the ordinary message renderer draws them. */
export function subagentBlocksAsMessages(blocks) {
  const messages = []
  for (const block of blocks || []) {
    if (!block || typeof block !== 'object') continue
    if (block.type !== 'tool' && block.role === 'user') {
      messages.push({ role: 'user', content: String(block.content || ''), id: `subagent-${messages.length}` })
      continue
    }
    let last = messages.at(-1)
    if (last?.role !== 'assistant') {
      last = { role: 'assistant', blocks: [], id: `subagent-${messages.length}` }
      messages.push(last)
    }
    last.blocks.push(block.type === 'tool' ? block : { type: 'text', content: String(block.content || '') })
  }
  return messages
}

// Each source returns what the panel shows: `status` (null until known),
// `provider` and `model`, `openChatId`, `unavailable` text, and the transcript.
function useHelperChat(target) {
  const conversation = useChatPreview(target.chatId)
  const data = conversation.data
  return {
    // The chat's detail carries its delegation status, so the preview learns
    // how the helper ended after the rows that opened it are gone.
    status: data?.detail?.helper_status || (data?.detail?.running ? 'running' : null),
    provider: target.provider, model: target.model,
    openChatId: conversation.isUnavailable ? null : target.chatId,
    unavailable: conversation.isUnavailable ? 'This helper’s chat isn’t available. It may have been deleted.' : null,
    contentKey: data, contentStart: data?.start,
    transcript: { chatId: target.chatId, messages: data?.messages || [], pending: conversation.isPending,
      failed: conversation.isError, onRetry: conversation.refetch,
      earlier: conversation.hasNextPage
        ? { loading: conversation.isFetchingNextPage, failed: conversation.isEarlierError,
          onLoad: conversation.fetchNextPage } : null },
  }
}

// The read reports the helper's status, so reading stops once it is terminal.
function useRecordedHelper({ chatId, taskId, status: rowStatus }, embedded) {
  const [state, setState] = useState({ phase: 'loading' })
  const status = state.status || rowStatus
  const refresh = !!status && !isTerminalHelperStatus(status) && state.phase !== 'unavailable'

  useEffect(() => {
    const controller = new AbortController()
    let timer = null
    async function load() {
      try {
        const response = await apiFetch(`/chats/${encodeURIComponent(chatId)}/helpers/${encodeURIComponent(taskId)}`,
          { signal: controller.signal })
        if (response.status === 404) return setState({ phase: 'unavailable' })
        if (!response.ok) throw new Error(`Request failed (${response.status})`)
        const data = await response.json()
        // A Möbius helper's conversation is its own chat, which Open chat reaches.
        setState({ phase: 'ready', status: data.status, provider: data.provider, truncated: !!data.truncated,
          messages: subagentBlocksAsMessages(data.blocks), childChatId: data.child_chat_id || null })
      } catch (error) {
        if (error?.name === 'AbortError') return
        // A failed live refresh keeps the conversation already on screen.
        setState(prev => prev.phase === 'ready' ? prev : { phase: 'error' })
      }
      if (refresh && !controller.signal.aborted) timer = setTimeout(load, RECORDED_REFRESH_MS)
    }
    load()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [chatId, taskId, refresh])

  const ready = state.phase === 'ready'
  return {
    status: state.status || null, provider: state.provider,
    openChatId: state.childChatId || null,
    unavailable: state.phase === 'unavailable'
      ? 'This helper’s conversation isn’t available. Its record may have been cleaned up.' : null,
    contentKey: state,
    transcript: {
      // A helper's tool outputs and thinking live under its own chat, which
      // only the owner's session may read.
      chatId: (!embedded && state.childChatId) || chatId,
      messages: ready ? state.messages : [], pending: state.phase === 'loading', failed: state.phase === 'error',
      emptyText: 'The helper hasn’t done anything yet.',
      lead: ready && state.truncated
        ? <p className="integrated-chat__notice">Showing the most recent part of a long conversation.</p> : null,
    },
  }
}

export default function HelperPreview({
  target, embedded = false, host, hostRef, composerRef, opener, onDismiss, onClose, onInternalNav,
  rise = false, enter = true, closing = false, closable = true,
}) {
  // A preview is keyed per helper, so its kind, and this hook, never change.
  const useSource = target.kind === 'chat' ? useHelperChat : useRecordedHelper
  const source = useSource(target, embedded)
  const registry = catalogProviders(modelQueries.registry.useQuery().data)
  const engine = source.provider ? helperEngine({ provider: source.provider, model: source.model || '' }, registry) : null
  // Until the helper's own read reports it, the row's status.
  const status = source.status || target.status
  const href = source.openChatId ? `/shell?chat=${encodeURIComponent(source.openChatId)}` : null
  const open = href && onInternalNav ? () => onInternalNav(new URL(href, window.location.origin)) : null

  return <IntegratedChatPanel host={host} hostRef={hostRef} composerRef={composerRef} opener={opener}
    rise={rise} enter={enter} closing={closing} closable={closable} onDismiss={onDismiss}
    title={target.title} status={[engine, status && helperPresentation(status).label].filter(Boolean).join(' · ')}
    openChat={href ? { href, onOpen: open } : null} onClose={onClose}
    contentKey={source.contentKey} contentStart={source.contentStart}>
    {source.unavailable
      ? <p className="integrated-chat__notice">{source.unavailable}</p>
      : <PreviewTranscript {...source.transcript} onInternalNav={onInternalNav} />}
  </IntegratedChatPanel>
}
