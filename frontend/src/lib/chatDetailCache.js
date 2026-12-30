import { cacheOwnerEnvelope, ownerEnvelope, retainNewerOwnerEnvelope } from './ownerProjectionEnvelope.js'

/** A return-to-latest fetch may finish after a newer stream/runtime projection.
 * Publish its transcript window while retaining the newest complete owner
 * envelope, then hand the accepted cache value to the mounted view. */
export function acceptReturnToLatestDetail(queryClient, key, latest) {
  return queryClient.setQueryData(key, existing => retainNewerOwnerEnvelope(existing, latest)) ?? latest
}
// Canonical cache projection for GET /api/chats/{id}: the shape ChatView mounts
// from on activation, kept as one cache convention rather than a second,
// parallel one.

// Ordinary background persistence keeps the same recent page a cold activation
// asks the server for. The explicit reload handoff deliberately bypasses this
// projection so the currently loaded reader can restore its exact coordinate.
export const CHAT_DETAIL_PERSISTED_MESSAGE_LIMIT = 20

export function messageKey(message, index = 0) {
  if (!message) return null
  if (message.id != null) return String(message.id)
  if (message.cid != null) return String(message.cid)
  return `${message.role}-${message.ts ?? index}`
}

/** The one pre-persistence address shared by a live assistant and its row. */
export function assistantAnchorKey(index) {
  return `assistant-${index}`
}

/** True when a durable address names this row through any identity the row
 * has carried. The primary DOM key stays id-first for existing positions;
 * cid and role/timestamp aliases bridge optimistic and legacy lifetimes. */
export function messageMatchesKey(message, index, key) {
  if (!message || key == null) return false
  const target = String(key)
  if (target.startsWith('question:')) return (message.blocks || []).some(block =>
    block.type === 'question' && block.question_id === target.slice('question:'.length))
  if (messageKey(message, index) === target) return true
  if (message.cid != null && String(message.cid) === target) return true
  const role = message.role
  if (message.ts != null && `${role}-${message.ts}` === target) return true
  return `${role}-${index}` === target
}

/** True when the durable transcript contains the named unanswered question. */
export function hasPendingQuestionMessage(messages, pendingQuestionId) {
  if (!pendingQuestionId || !Array.isArray(messages)) return false
  return messages.some(message => (
    message?.role === 'assistant'
    && (message.blocks || []).some(block => (
      block?.type === 'question'
      && block.question_id === pendingQuestionId
      && !block.answers
    ))
  ))
}

/** Classify the strongest safe entry a canonical detail cache can provide.
 *
 * A saved row must be present in the cached window. Exact nested parts are a
 * DOM fact rather than a data fact: mount those caches behind the reveal gate
 * as `validating`, then let the scroll owner promote them only when the saved
 * part resolves in the committed cached DOM. A running cache additionally
 * waits for subscribe-time replay because persisted rows can lag the active
 * assistant; parked owner questions have no possible stream output. */
export function chatCacheEntryState(
  cached,
  savedAnchorKey = null,
  savedAnchorHasNestedPart = false,
) {
  if (cached?.restorationWindowComplete !== true || !Array.isArray(cached.messages)) {
    return 'missing'
  }
  if (
    cached.pending_question_id
    && !hasPendingQuestionMessage(
      cached.messages,
      cached.pending_question_id,
    )
  ) {
    return 'missing'
  }
  let containsAnchor = savedAnchorKey == null
  if (!containsAnchor) {
    const baseOffset = Number.isInteger(cached.offset) ? cached.offset : 0
    containsAnchor = cached.messages.some((message, index) => (
      messageKey(message, baseOffset + index) === String(savedAnchorKey)
      || (String(savedAnchorKey).startsWith('question:') && messageMatchesKey(message, baseOffset + index, savedAnchorKey))
      || (
        message?.role === 'assistant'
        && !message.hidden
        && assistantAnchorKey(baseOffset + index) === String(savedAnchorKey)
      )
      || (
        message?.role === 'user'
        && !message.hidden
        && message.kind !== 'continuation'
        && message.kind !== 'auto_continuation'
        && message.cid != null
        && String(message.cid) === String(savedAnchorKey)
      )
    ))
  }
  if (!containsAnchor) return 'missing'
  if (savedAnchorHasNestedPart) return 'validating'
  return cached.running && !cached.pending_question_id ? 'stream-catchup' : 'paintable'
}

/** The transcript entry phase a cache classification opens with. */
export function cacheEntryPhase(entryState) {
  if (entryState === 'paintable') return 'cached'
  return entryState === 'validating' ? 'cache-validating' : entryState
}

function settledToolBlocks(message) {
  const blocks = Array.isArray(message?.blocks) ? message.blocks : null
  if (!blocks?.some(block => block?.type === 'tool' && block.status === 'running')) {
    return message
  }
  return {
    ...message,
    blocks: blocks.map(block => (
      block?.type === 'tool' && block.status === 'running'
        ? { ...block, status: 'done' }
        : block
    )),
  }
}

// A detail cache carries the Chat row version it was built from. Runtime reads
// expose the same version without hydrating transcript JSON, so a retained
// chat can prove that its already-painted messages are still current. A
// pending-question marker additionally requires its actionable card: version
// equality cannot bless a truncated/poisoned transcript. Missing evidence
// fails closed and uses the full detail path once to seed the contract.
export function chatSnapshotMatchesRuntime(cached, runtime) {
  const sameVersion = typeof cached?.updated_at === 'string'
    && typeof runtime?.updated_at === 'string'
    && cached.updated_at === runtime.updated_at
  if (!sameVersion) return false
  // Cards projected beside the transcript can change without a transcript
  // write: settled Wait, terminal Goal and dependency cards, and restart
  // receipts with their resume hold (a Wait cancelled while idle, say).
  if (typeof runtime.lifecycle_projection_key === 'string'
    && cached.lifecycleProjectionKey !== runtime.lifecycle_projection_key) return false
  // A live snapshot can rotate assistant segments without advancing the
  // transcript version (notably at a steer cut). Once the server exposes the
  // owner, a legacy cache with no owner—or a cache for the sealed segment—is
  // not authoritative even when its transcript timestamp still matches.
  if (Object.prototype.hasOwnProperty.call(
    runtime || {}, 'active_assistant_message_id',
  )) {
    if (!Object.prototype.hasOwnProperty.call(
      cached || {}, 'activeAssistantMessageId',
    )) return false
    const cachedId = cached.activeAssistantMessageId || null
    const runtimeId = runtime.active_assistant_message_id || null
    if (cachedId !== runtimeId) return false
  }
  return !runtime.pending_question_id
    || hasPendingQuestionMessage(
      cached.messages,
      runtime.pending_question_id,
    )
}

/** Decide whether an idle runtime read disproves the retained transcript.
 * Live local work owns the surface until it settles; otherwise a missing or
 * moved durable version requires the authoritative detail path. */
export function shouldRefetchTranscriptForRuntime(
  cached,
  runtime,
  localAuthoritative = false,
) {
  return !runtime?.running
    && !localAuthoritative
    && !chatSnapshotMatchesRuntime(cached, runtime)
}

export function chatDetailCacheValue(data = {}) {
  const sourceWindowValid = Array.isArray(data.messages)
    && Number.isInteger(data.offset)
    && data.offset >= 0
    && Number.isInteger(data.total)
    && data.total >= 0
  const messages = Array.isArray(data.messages)
    ? data.messages.map(settledToolBlocks)
    : []
  const offset = Number.isInteger(data.offset) && data.offset >= 0
    ? data.offset
    : 0
  const total = Number.isInteger(data.total) && data.total >= 0
    ? data.total
    : null
  return cacheOwnerEnvelope({
    // Reject persisted legacy/poisoned cache shapes on first paint. This marker
    // is minted only by a canonical window that reaches the current tail and
    // survives later local/stream updates through existing spread paths.
    restorationWindowComplete: sourceWindowValid
      && data.offset + messages.length === data.total,
    updated_at: typeof data.updated_at === 'string' ? data.updated_at : null,
    lifecycleProjectionKey: typeof data.lifecycle_projection_key === 'string'
      ? data.lifecycle_projection_key : null,
    activeAssistantMessageId: data.active_assistant_message_id || null,
    recoveryRunId: data.recovery_run_id || null,
    handoff: data.handoff || null,
    runId: data.run_id || null,
    runStatus: data.run_status || null,
    runtimeRevision: Number.isSafeInteger(data.runtime_revision)
      ? data.runtime_revision
      : null,
    messages,
    total,
    offset,
    running: !!data.running,
    goal: data.goal && typeof data.goal === 'object' ? { ...data.goal } : null,
    pending_messages: Array.isArray(data.pending_messages)
      ? data.pending_messages
      : [],
    pending_revision: Number.isSafeInteger(data.pending_revision)
      ? data.pending_revision
      : 0,
    pending_question_id: data.pending_question_id || null,
    // Legacy fixtures without a version still carry the list; production
    // projections include the complete envelope below.
    owner_requests: Array.isArray(data.owner_requests) ? data.owner_requests : [],
    waits: Array.isArray(data.waits) ? data.waits : [],
    turn_results: data.turn_results || null,
    background_helpers: data.background_helpers
      && typeof data.background_helpers === 'object'
      ? data.background_helpers
      : { count: 0, items: [] },
    chatInfo: {
      provider: data.provider || 'claude',
      session_id: data.session_id || null,
      created_by_app_id: data.created_by_app_id ?? null,
      provider_switch_locked: data.provider_switch_locked === true,
      agent_settings_json: data.agent_settings_json || null,
      effective: data.effective_agent_settings || {},
      has_assistant_turns: !!data.has_assistant_turns,
      auto_resume_on_limit: !!data.auto_resume_on_limit,
      // {id, name, root_path} when the chat belongs to a live project — the
      // composer's @-mention of project files activates on this.
      project: data.project || null,
      // {chat_id, title, through_count, available} for a branch: where its
      // copied history ends and which chat it came from (BranchOrigin).
      branch_origin: data.branch_origin || null,
      // How many of the first messages a shared project's agent never got
      // (AgentStartsHere marks where they end).
      agent_unseen_count: data.agent_unseen_count || 0,
      helper_delegation_id: data.helper_delegation_id || null,
      helper_parent_chat_id: data.helper_parent_chat_id || null,
    },
  }, ownerEnvelope(data))
}

/** A bounded historical reveal is not the conversation tail. */
export function hasUnloadedNewerMessages(window) {
  return Number.isInteger(window?.total)
    && Number.isInteger(window?.offset)
    && Array.isArray(window?.messages)
    && window.total > window.offset + window.messages.length
}

export function compactPersistedChatDetailCacheValue(
  data,
  messageLimit = CHAT_DETAIL_PERSISTED_MESSAGE_LIMIT,
) {
  if (!data || !Array.isArray(data.messages) || data.messages.length <= messageLimit) {
    return data
  }
  const removedCount = data.messages.length - messageLimit
  return {
    ...data,
    messages: data.messages.slice(-messageLimit),
    offset: Math.max(0, Number(data.offset) || 0) + removedCount,
  }
}

/** Choose the query-cache window for an optimistic server-behind handoff.
 * A concurrent non-empty publication wins; an empty cache cannot erase the
 * mounted transcript merely because [] is truthy. */
export function optimisticHandoffWindow(existing, mountedMessages, mountedOffset) {
  if (Array.isArray(existing?.messages) && existing.messages.length > 0) {
    return {
      messages: existing.messages,
      offset: Number.isInteger(existing.offset) ? existing.offset : mountedOffset,
      restorationWindowComplete: existing.restorationWindowComplete === true,
    }
  }
  return {
    messages: mountedMessages,
    offset: mountedOffset,
    restorationWindowComplete: true,
  }
}

function durableMessageIdentity(message) {
  if (!message) return null
  if (message.id != null) return `id:${message.id}`
  if (message.cid != null) return `cid:${message.cid}`
  if (message.ts != null) return `ts:${message.role || ''}:${message.ts}`
  return null
}

export function mergeRecentMessagesIntoLoadedWindow({
  loadedMessages,
  loadedOffset,
  recentMessages,
  recentOffset,
  preserveLocalSuffix = false,
}) {
  const recent = Array.isArray(recentMessages) ? recentMessages : []
  const fallback = {
    messages: recent,
    offset: Number.isInteger(recentOffset) ? recentOffset : 0,
    verified: false,
  }
  if (!Array.isArray(loadedMessages) || loadedMessages.length === 0) {
    return { ...fallback, verified: true }
  }
  if (!Number.isInteger(loadedOffset) || !Number.isInteger(recentOffset)) return fallback

  const prefixLength = recentOffset - loadedOffset
  if (prefixLength < 0 || prefixLength > loadedMessages.length || recent.length === 0) {
    return fallback
  }
  const overlapLength = Math.min(loadedMessages.length - prefixLength, recent.length)
  if (overlapLength <= 0) return fallback
  for (let index = 0; index < overlapLength; index += 1) {
    const loadedId = durableMessageIdentity(loadedMessages[prefixLength + index])
    const recentId = durableMessageIdentity(recent[index])
    if (!loadedId || loadedId !== recentId) return fallback
  }
  const localSuffix = preserveLocalSuffix
    ? loadedMessages.slice(prefixLength + overlapLength)
    : []
  return {
    messages: [...loadedMessages.slice(0, prefixLength), ...recent, ...localSuffix],
    offset: loadedOffset,
    verified: true,
  }
}
