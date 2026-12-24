/* New chat inside a project, as in the Möbius sidebar: its tab opens at once
   under an id this page mints, and the chat is created behind it. Any number
   can be on their way together; one whose creation failed keeps its tab (and
   what was typed in it) until it is retried or closed.

   The rules for what a creation's answer means and when a failed one is tried
   again are the Möbius New chat's own (newChatPolicy). Shell runs those for its
   one New chat and its panes; a project has many at once, in its own tabs, and a
   link member's page has no Shell. Each session is shaped as ChatView's
   `newChatSession`, with its own `onSubmit` and `onRetry`. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useRecoveryGeneration } from '../../hooks/useOnlineStatus.js'
import {
  failedNewChatPresentation, reconcileNewChatIntentCreate, shouldRetryNewChatAllocation,
} from '../Shell/newChatPolicy.js'

// `create` is idempotent on the id. The blank a New chat reopened may have been
// used, named, archived or deleted in another browser since this page listed
// it; a new conversation then gets a chat of its own.
async function createUntouched(create, id) {
  let chat = null
  let verdict
  try {
    chat = await create(id)
    verdict = chat.has_messages || chat.title_locked || chat.archived_at ? 'occupied' : 'empty'
  } catch (cause) {
    if (cause?.status !== 409) throw cause
    verdict = 'tombstoned'
  }
  const { action, chatId } = reconcileNewChatIntentCreate(id, verdict)
  return action === 'accept' ? chat : create(chatId)
}

export default function useProjectNewChats({
  // (id, options) => the created chat, already in the project's list.
  onCreate,
  // (from, to): the chat got another id than the tab opened under.
  onReplace,
  // (id, text): send what was submitted before the chat existed.
  onSend,
  // The chat in front, or null: a queued message is sent by its own composer.
  chatInFront = null,
}) {
  const [sessions, setSessions] = useState(() => new Map())
  const sessionsRef = useRef(sessions)
  const recoveryGeneration = useRecoveryGeneration()
  const live = useRef(null)
  live.current = { onCreate, onReplace, onSend, recoveryGeneration }

  const put = useCallback((id, session) => {
    const next = new Map(sessionsRef.current)
    if (session) next.set(id, session)
    else next.delete(id)
    sessionsRef.current = next
    setSessions(next)
  }, [])
  // Changes a session still waiting; one whose tab was closed stays gone.
  const change = useCallback((id, patch) => {
    const session = sessionsRef.current.get(id)
    if (session) put(id, { ...session, ...patch })
  }, [put])

  const settle = useCallback(async (id) => {
    const { options } = sessionsRef.current.get(id)
    change(id, { failure: null, reason: '' })
    let chat
    try {
      chat = await createUntouched(nextId => live.current.onCreate(nextId, options), id)
    } catch (cause) {
      const verdict = globalThis.navigator?.onLine === false ? 'offline' : 'error'
      change(id, failedNewChatPresentation({ reason: cause?.message || '' }, verdict, live.current.recoveryGeneration))
      return
    }
    const session = sessionsRef.current.get(id)
    if (!session) return
    const chatId = String(chat.id)
    if (chatId !== id) live.current.onReplace(id, chatId)
    put(id, null)
    if (session.submitted) put(chatId, { ...session, chatId, materialized: true })
  }, [change, put])

  const start = useCallback((id, options = {}) => {
    const retry = () => { if (sessionsRef.current.get(id)?.failure) void settle(id) }
    put(id, {
      chatId: id,
      options,
      materialized: false,
      chatInfo: null,
      failure: null,
      reason: '',
      submitted: false,
      onSubmit: text => { change(id, { submitted: true, text }); retry() },
      onRetry: retry,
    })
    void settle(id)
  }, [change, put, settle])

  const forget = useCallback(id => { if (sessionsRef.current.has(id)) put(id, null) }, [put])

  // A failed creation tries again once the connection is proven back.
  useEffect(() => {
    for (const [id, session] of sessionsRef.current) {
      if (shouldRetryNewChatAllocation(session, recoveryGeneration)) void settle(id)
    }
  }, [recoveryGeneration, settle])

  const front = chatInFront == null ? null : sessions.get(chatInFront)
  useEffect(() => {
    if (!front?.materialized) return
    live.current.onSend?.(front.chatId, front.text)
    put(front.chatId, null)
  }, [front, put])

  return { sessions, start, forget }
}
