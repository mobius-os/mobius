/* New chat inside a project, as in the Möbius sidebar: its tab opens at once
   under an id this page mints, and the chat is created behind it. Any number
   can be on their way together; one whose creation failed keeps its tab (and
   what was typed in it) until it is retried or closed. Those not finished are
   saved with the project's open tabs, so they survive leaving the project or a
   reload.

   The rules for what a creation's answer means and when a failed one is tried
   again are the Möbius New chat's own (newChatPolicy). Shell runs those for its
   one New chat and its panes; a project has many at once, in its own tabs, and a
   link member's page has no Shell. Each session is shaped as ChatView's
   `newChatSession`, with its own `onSubmit` and `onRetry`.

   A message sent before its chat existed stays with the session until that chat
   sends it (`takeMessage`): only the open chat knows when it can, and until then
   the message is still waiting, whatever is in front. */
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
  // The unfinished ones this browser tab saved (projectOpenTabs).
  saved = [],
  // (id, options) => the created chat, already in the project's list.
  onCreate,
  // (from, to): the chat got another id than the tab opened under.
  onReplace,
}) {
  // The first render already has the saved ones: the project closes the tab of a
  // chat it knows nothing about.
  const [sessions, setSessions] = useState(() => new Map(saved.map(kept => [kept.chatId, newSession(kept)])))
  const sessionsRef = useRef(sessions)
  const mountedRef = useRef(false)
  const recoveryGeneration = useRecoveryGeneration()
  const live = useRef(null)
  live.current = { onCreate, onReplace, recoveryGeneration }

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
      if (!mountedRef.current) return
      const verdict = globalThis.navigator?.onLine === false ? 'offline' : 'error'
      change(id, failedNewChatPresentation({ reason: cause?.message || '' }, verdict, live.current.recoveryGeneration))
      return
    }
    // Left meanwhile: what was saved asks again, for the same chat, on return.
    const session = mountedRef.current && sessionsRef.current.get(id)
    if (!session) return
    const chatId = String(chat.id)
    if (chatId !== id) live.current.onReplace(id, chatId)
    put(id, null)
    if (session.submitted) put(chatId, { ...newSession({ ...session, chatId, materialized: true }), startedAt: session.startedAt })
  }, [change, put])

  function newSession({ chatId, options = {}, text = null, materialized = false }) {
    const retry = () => { if (sessionsRef.current.get(chatId)?.failure) void settle(chatId) }
    // Gives the message out once, however often the chat asks.
    const takeMessage = () => {
      const waiting = sessionsRef.current.get(chatId)
      if (!waiting?.materialized) return null
      put(chatId, null)
      return waiting.text
    }
    return {
      chatId,
      options,
      startedAt: new Date().toISOString(),
      materialized,
      chatInfo: null,
      failure: null,
      reason: '',
      submitted: text != null,
      text,
      onSubmit: message => { change(chatId, { submitted: true, text: message }); retry() },
      onRetry: retry,
      takeMessage,
    }
  }

  function start(chatId, options) {
    put(chatId, newSession({ chatId, options }))
    void settle(chatId)
  }

  const forget = useCallback(id => { if (sessionsRef.current.has(id)) put(id, null) }, [put])

  useEffect(() => {
    mountedRef.current = true
    for (const [id, session] of sessionsRef.current) {
      if (!session.materialized) void settle(id)
    }
    return () => { mountedRef.current = false }
  }, [settle])

  // A failed creation tries again once the connection is proven back.
  useEffect(() => {
    for (const [id, session] of sessionsRef.current) {
      if (shouldRetryNewChatAllocation(session, recoveryGeneration)) void settle(id)
    }
  }, [recoveryGeneration, settle])

  return { sessions, start, forget }
}
