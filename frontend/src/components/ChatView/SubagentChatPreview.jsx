/* A helper conversation its parent chat recorded (a provider Task/Agent
   subagent, or a delegation read through its parent) in the integrated
   preview panel, rendered as ordinary chat messages. */
import { useEffect, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import IntegratedChatPanel, { PreviewTranscript } from './IntegratedChatPanel.jsx'
import { helperPresentation, isTerminalHelperStatus } from './workingHelper.js'

// Unfinished helpers may resume even after their row disappears. Keep reading
// while the preview is open; terminal or unavailable ones stop.
const LIVE_REFRESH_MS = 3000

const PROVIDER_NAMES = { claude: 'Claude', codex: 'Codex', mobius: 'Möbius' }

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

async function readSubagent(chatId, taskId, signal) {
  const response = await apiFetch(
    `/chats/${encodeURIComponent(chatId)}/helpers/${encodeURIComponent(taskId)}`,
    { signal },
  )
  if (response.status === 404) return { phase: 'unavailable' }
  if (!response.ok) throw new Error(`Request failed (${response.status})`)
  const data = await response.json()
  return {
    phase: 'ready', status: data.status, messages: subagentBlocksAsMessages(data.blocks), truncated: !!data.truncated,
    provider: data.provider,
    // A Möbius helper's conversation is its own chat, which Open chat reaches.
    childChatId: data.child_chat_id || null,
  }
}

export default function SubagentChatPreview({ target, hostRef, composerRef, opener, onClose, onInternalNav }) {
  const { chatId, taskId, title, status } = target
  const [state, setState] = useState({ phase: 'loading' })
  const currentStatus = state.status || status
  const refresh = !!currentStatus && !isTerminalHelperStatus(currentStatus) && state.phase !== 'unavailable'

  useEffect(() => {
    const controller = new AbortController()
    let timer = null
    async function load() {
      try {
        setState(await readSubagent(chatId, taskId, controller.signal))
      } catch (error) {
        if (error?.name === 'AbortError') return
        // A failed live refresh keeps the conversation already on screen.
        setState(prev => prev.phase === 'ready' ? prev : { phase: 'error' })
      }
      if (refresh && !controller.signal.aborted) timer = setTimeout(load, LIVE_REFRESH_MS)
    }
    load()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [chatId, taskId, refresh, status])

  const href = state.childChatId ? `/shell?chat=${encodeURIComponent(state.childChatId)}` : null
  const open = href && onInternalNav ? () => onInternalNav(new URL(href, window.location.origin)) : null
  const ready = state.phase === 'ready'

  return <IntegratedChatPanel hostRef={hostRef} composerRef={composerRef} opener={opener} title={title}
    status={[PROVIDER_NAMES[state.provider], helperPresentation(currentStatus).label].filter(Boolean).join(' · ')}
    openChat={href ? { href, onOpen: open } : null} onClose={onClose}
    contentKey={state}>
    {state.phase === 'unavailable'
      ? <p className="integrated-chat__notice">This helper’s conversation isn’t available. Its record may have been cleaned up.</p>
      : <PreviewTranscript chatId={chatId} messages={ready ? state.messages : []} onInternalNav={onInternalNav}
          pending={state.phase === 'loading'} failed={state.phase === 'error'}
          emptyText="The helper hasn’t done anything yet."
          lead={ready && state.truncated
            ? <p className="integrated-chat__notice">Showing the most recent part of a long conversation.</p> : null} />}
  </IntegratedChatPanel>
}
