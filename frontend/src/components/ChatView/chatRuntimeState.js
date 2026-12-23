/* Pure chat-runtime helpers for queue/stream state decisions.
 * ChatView owns side effects; this file owns small branch conditions that need
 * focused tests because mobile timing regressions repeatedly happened here.
 */

import { groupActivityRuns } from './activityGrouping.js'
import { stripAugmentation } from './msgText.js'
import { hasPendingQuestionMessage } from '../../lib/chatDetailCache.js'
import { parseApiTimestamp } from '../../lib/dateTimeFormat.js'

export function isContinuationMessage(message) {
  return message?.kind === 'continuation'
    || message?.kind === 'auto_continuation'
}

/** An added `/btw` answer: kept context for the agent, never an owner message. */
export function isSideQuestionMessage(message) {
  return message?.kind === 'side_question'
}

/** True when a failed chat activation never reached a working server: the
 * device or proxy could not connect, the read timed out, or the server
 * answered as a restarting or failing service does (408 or 5xx). */
export function activationServerUnreachable(error) {
  const message = String(error?.message || '')
  return (error?.name === 'TypeError'
      && /failed to fetch|networkerror|load failed|fetch failed/i.test(message))
    || error?.name === 'TimeoutError'
    || /^(?:CHAT_RUNTIME_FAILED|CHAT_LOAD_FAILED)_(?:408|5\d\d)$/.test(message)
}

const READABLE_CACHE_STATES = new Set(['paintable', 'stream-catchup'])

/** Whether a failed activation opens the chat's cached latest messages,
 * read-only, in place of a saved reading position the cache cannot resolve.
 * Only an unreachable server allows it: a server that answered could have
 * resolved the position, and a search or decision reveal must land on its
 * own row. `latestCacheState` classifies the cache with no reading anchor. */
export function opensOfflineLatestFrame({ error, searchActivation, latestCacheState }) {
  return !searchActivation
    && activationServerUnreachable(error)
    && READABLE_CACHE_STATES.has(latestCacheState)
}

/** Whether an activation keeps the offline latest frame on screen while it
 * asks the server again. The saved position leaves the cache unable to open at
 * that position on its own — `missing` (the row is absent) or `validating` (the
 * row is cached but its nested coordinate is still unproven) — and hiding the
 * frame on every quiet retry would blank a readable chat for the whole restart.
 * This only preserves the already-shown frame: it never grants reuse. Verified
 * reuse stays gated on the classifier's complete-window proof
 * (`READABLE_CACHE_STATES`), so a kept frame still re-reads and re-validates,
 * and the nested anchor is resolved by that proof, never by the fallback.
 * A search or decision reveal is a different reading intent, not the quiet
 * retry this frame belongs to: it must wait for its own row, never inherit the
 * unrelated latest tail, so a reveal never keeps the frame. */
export function activationKeepsOfflineFrame({
  offlineFrameShown, searchActivation, cacheState, latestCacheState,
}) {
  return offlineFrameShown
    && !searchActivation
    && !READABLE_CACHE_STATES.has(cacheState)
    && READABLE_CACHE_STATES.has(latestCacheState)
}

const ACTIVATION_RETRY_DELAYS_MS = [1000, 3000, 8000, 15000, 30000]

/** Delay before quietly retrying a failed chat activation, or null to stop.
 * Only transport/server failures are retried; permanent client errors and
 * missing chats need a different remedy. The schedule spans a server restart,
 * and a timed-out read is still running server-side, so the next one waits at
 * least as long as the read timeout: one load in flight at a time. */
export function activationRetryDelay(error, attempt, readTimeoutMs) {
  const message = String(error?.message || '')
  const transient = activationServerUnreachable(error)
    || /^(?:CHAT_RUNTIME_FAILED|CHAT_LOAD_FAILED)_(?:425|429)$/.test(message)
    || message === 'CHAT_RUNTIME_OUT_OF_ORDER'
  const delay = transient ? ACTIVATION_RETRY_DELAYS_MS[attempt] : undefined
  if (delay === undefined) return null
  return error?.name === 'TimeoutError' ? Math.max(delay, readTimeoutMs) : delay
}

/** The chat body's entry frame and whether Shell may present it (Shell holds
 * the launch cover or the previous chat until then).
 * - The empty state means "nothing happened yet", so it never covers a failed
 *   load: after an error nobody knows whether the chat is empty.
 * - The load error wins over a cached running marker, and it is stable as soon
 *   as it renders. While quiet retries run it stays up, saying so, rather than
 *   holding Shell or flashing per attempt.
 * - A saved window the owner already read presents at once, idle or
 *   mid-reply: reopening a chat should not wait on the network. It opens at
 *   the reader's saved coordinate; runtime truth and any live reply reconcile
 *   beneath it. Controls that act on live state wait for it (see
 *   liveControlsReady).
 * - Otherwise a transcript or empty frame waits for runtime truth; a cold
 *   activation or a failed one over a safe cached transcript is stable early. */
export function chatEntryFrame({
  messageCount,
  loading,
  loadError,
  activationRetrying,
  turnActive,
  activationPhase,
  activationSettled,
  transcriptPaintable,
  cachedFrame = false,
}) {
  const empty = messageCount === 0
  const showLoadError = empty && (activationRetrying || (loadError && !loading))
  const showEmpty = empty && !loadError && !activationRetrying && !turnActive && !loading
  const displayReady = showLoadError
    || activationPhase === 'cold'
    || (cachedFrame && !loading && !empty)
    || (activationSettled && !loading && (transcriptPaintable || showEmpty))
    || (activationPhase === 'error' && !loading && transcriptPaintable)
  return { showEmpty, showLoadError, displayReady }
}

/** Which controls a chat frame may offer, by activation phase. A saved frame
 * presents before runtime truth, so its liveness, queue and open cards are
 * provisional: Send, a reply's Try again, answers and Resume (`act`) wait for
 * activation to settle. Stop (`stop`), whose queue resend is a send, waits
 * too, and stays available on a failed activation, where the frame may show a
 * turn that is still running and Stop is the only way to end it. */
export function liveControlsReady(activationPhase, activationSettled) {
  return { act: !!activationSettled, stop: !!activationSettled || activationPhase === 'error' }
}

const ANSWER_BEFORE_ACTIVATION = 'This chat is still loading. Your choice is still here — submit it again in a moment.'

/** The refusal an answer tapped before activation settles reports on its own
 * card. Shaped as a 409 so the card shows this detail and keeps the choice. */
export function answerBeforeActivationError() {
  return Object.assign(new Error(ANSWER_BEFORE_ACTIVATION), {
    status: 409,
    detail: ANSWER_BEFORE_ACTIVATION,
  })
}

/** Display-only history of a pause that a later continuation resolved. It
 * wraps the original pause as `source`, so the card classifies it exactly as
 * the live pause card did, and its distinct type keeps every Resume,
 * tail-recovery and nudge path from treating it as actionable. */
export const PAUSE_RECORD_BLOCK = 'pause_record'

// Continuations the owner or a parent agent chose. Each stays visible even
// when the work paused again immediately.
const DELIBERATE_CONTINUATIONS = new Set(['manual', 'question_answer', 'helper_answer'])

// A continuation marker, or a recovery run's answer carrying its projected
// continuation reason, resumes whatever the previous visible row paused.
const resumesPreviousRow = message => isContinuationMessage(message)
  || (message?.role === 'assistant' && !!message.continuation_reason)

// Nothing but lifecycle history would remain once the pause block is gone.
const onlyLifecycle = (row, remainingBlocks) => remainingBlocks.length === 0
  && !row.goal_summaries?.length && !row.wait_summaries?.length

const samePause = (a, b) => (a?.pause?.kind ?? null) === (b?.pause?.kind ?? null)
  && (a?.code ?? null) === (b?.code ?? null)

/**
 * A confirmed continuation settles its actionable pause into a history record:
 * the chat keeps showing that work paused (a platform update, low storage, a
 * limit) beside the resume notice, without a stale Resume control or "will
 * continue" copy. An automatic retry that paused again for the same cause and
 * produced nothing else is hidden, so a re-parking wait reads as one pause and
 * one resume; a different cause or a deliberate continuation keeps its record.
 * The durable transcript is untouched. Runtime and stream identity can confirm
 * the successor before its transcript row has been hydrated.
 */
export function supersedeResumedPauseBlocks(messages, {
  running = false,
  activeAssistantMessageId = null,
  streamAssistantMessageId = null,
} = {}) {
  if (!Array.isArray(messages) || messages.length === 0) return messages

  let projected = messages
  let previousVisibleIndex = -1
  let activeAssistantInTranscript = false
  // For each resuming row, the pause it settled: the cause a retry repeats.
  const pauseResumedBy = new Map()
  const supersedePause = index => {
    const previous = projected[index]
    const blocks = Array.isArray(previous?.blocks) ? previous.blocks : []
    const tail = blocks.at(-1)
    if (previous?.role !== 'assistant' || tail?.type !== 'error'
        || tail.resumable !== true) return null
    if (projected === messages) projected = [...messages]
    const remainingBlocks = blocks.slice(0, -1)
    const repeated = pauseResumedBy.get(index)
    if (repeated && samePause(repeated, tail) && onlyLifecycle(previous, remainingBlocks)
        && !DELIBERATE_CONTINUATIONS.has(previous.continuation_reason)) {
      projected[index] = { ...previous, blocks: [], hidden: true }
      return repeated
    }
    projected[index] = {
      ...previous,
      blocks: [...remainingBlocks, {
        type: PAUSE_RECORD_BLOCK, source: tail,
        ...(tail.raw_index != null ? { raw_index: tail.raw_index } : {}),
      }],
    }
    return tail
  }
  for (let index = 0; index < messages.length; index += 1) {
    const message = messages[index]
    if (message?.role === 'assistant' && message.id === activeAssistantMessageId) {
      activeAssistantInTranscript = true
    }
    if (message?.hidden) continue

    if (resumesPreviousRow(message) && previousVisibleIndex >= 0) {
      const settled = supersedePause(previousVisibleIndex)
      if (settled) pauseResumedBy.set(index, settled)
    }

    previousVisibleIndex = index
  }
  const previous = projected[previousVisibleIndex]
  if (running && activeAssistantMessageId
      && streamAssistantMessageId === activeAssistantMessageId
      && !activeAssistantInTranscript && previous?.id
      && !(previous.blocks || []).some(block => block.type === 'question' && !block.answers)) {
    supersedePause(previousVisibleIndex)
  }
  return projected
}

const EMPTY_TIMELINE = new Map()
const combinedRecoveryRows = new WeakMap()
const sameRecoveryEvent = (a, b) => a.type === b.type && a.source === b.source
  && a.ts === b.ts && a.reason === b.reason

// The same resumed row and events reuse one display copy, so the reply
// projection's identity check keeps the rendered answer across recomputes.
function withRecoveryEvents(row, events) {
  const cached = combinedRecoveryRows.get(row)
  if (cached?.recovery_events.length === events.length
      && cached.recovery_events.every((event, index) => sameRecoveryEvent(event, events[index]))) {
    return cached
  }
  const combined = { ...row, recovery_events: events }
  combinedRecoveryRows.set(row, combined)
  return combined
}

// Each settled pause row and the visible row that resumed it.
function eachRecoveryPair(messages, visit) {
  let previousIndex = -1
  for (let index = 0; index < messages.length; index += 1) {
    const row = messages[index]
    if (row?.hidden) continue
    const pause = messages[previousIndex]?.blocks?.at(-1)
    if (resumesPreviousRow(row) && pause?.type === PAUSE_RECORD_BLOCK) visit(previousIndex, index, pause)
    previousIndex = index
  }
}

// Helpers a restart interrupted, keyed by the resumed row whose card they
// join: running at the park, ended by that restart before the chat resumed,
// and drawn between the pause and the resume. A drain parks every live run at
// once, so a helper may end a moment before its parent's recorded park.
function restartHelpers({ messages, slots = EMPTY_TIMELINE, positions = EMPTY_TIMELINE }) {
  const found = new Map()
  eachRecoveryPair(messages, (previousIndex, index, pause) => {
    const previous = messages[previousIndex]
    const row = messages[index]
    if (pause.source?.pause?.kind !== 'restart' || row.continuation_reason !== 'restart') return
    const pauseIndex = pause.raw_index ?? previous.blocks.length - 1
    const eligible = (note, onPause) => note.type === 'helper_result' && note.status === 'interrupted'
      && parseApiTimestamp(note.started_at) <= previous.restart_paused_ts
      && parseApiTimestamp(note.restart_interrupted_at) <= row.ts
      && (!onPause || note.display_position?.block_index >= pauseIndex)
    const notes = new Set()
    for (let boundary = previousIndex; boundary <= index; boundary += 1) {
      const id = messages[boundary]?.id
      if (boundary < index && id != null) {
        for (const note of positions.get(id) || []) if (eligible(note, boundary === previousIndex)) notes.add(note)
      }
      if (boundary > previousIndex) {
        for (const note of slots.get(boundary) || []) if (eligible(note, false)) notes.add(note)
      }
    }
    if (notes.size) found.set(index, notes)
  })
  return found
}

function withoutNotes(timeline, drop) {
  if (!drop.size) return timeline
  const strip = (map = EMPTY_TIMELINE) => {
    let result = map
    for (const [key, notes] of map) {
      const kept = notes.filter(note => !drop.has(note))
      if (kept.length === notes.length) continue
      if (result === map) result = new Map(map)
      if (kept.length) result.set(key, kept)
      else result.delete(key)
    }
    return result
  }
  return { ...timeline, slots: strip(timeline.slots), positions: strip(timeline.positions) }
}

// Fold each settled pause into the notice of the row that resumed it, on the
// timeline after ordinary folding. A peer note or helper result still drawn
// between them (in a slot, after the pause on its row, or on a hidden carrier)
// is a boundary like prose, questions and Goal/Wait outcomes. `helpers` were
// lifted out beforehand and join the card; `joined` reports whose did.
function combineFolded(timeline, helpers, joined) {
  const { messages, slots = EMPTY_TIMELINE, positions = EMPTY_TIMELINE } = timeline
  let result = messages
  const write = (index, row) => {
    if (result === messages) result = [...messages]
    result[index] = row
  }
  eachRecoveryPair(messages, (previousIndex, index, pause) => {
    const previous = result[previousIndex]
    const row = messages[index]
    const remaining = previous.blocks.slice(0, -1)
    // A restart park keeps its own time: the resumed run moves run_ended_ts.
    const pausedAt = (pause.source?.pause?.kind === 'restart' ? previous.restart_paused_ts : undefined)
      ?? previous.run_ended_ts
    // A resumed row that paused again folds only when its own resume is
    // already recorded; otherwise its notice would disappear.
    const folds = onlyLifecycle(previous, remaining)
      && (!previous.continuation_reason || !!previous.recovery_events)
    if (!folds && !remaining.length) return
    // Activity drawn before the pause on a row that stays visible keeps its
    // place there; a hidden row keeps nothing, so any of it is a boundary.
    const pauseIndex = pause.raw_index ?? remaining.length
    const onPause = previous.id != null ? positions.get(previous.id) || [] : []
    if (onPause.some(note => folds || !(note.display_position?.block_index < pauseIndex))) return
    for (let boundary = previousIndex + 1; boundary <= index; boundary += 1) {
      if (slots.get(boundary)?.length) return
      const id = messages[boundary]?.id
      if (boundary < index && id != null && positions.get(id)?.length) return
    }
    const interruptions = [...(helpers.get(index) || [])]
      .map(note => ({ type: 'helper', source: note, ts: parseApiTimestamp(note.restart_interrupted_at) }))
      .sort((a, b) => a.ts - b.ts)
    if (interruptions.length) joined.add(index)
    write(previousIndex, folds ? { ...previous, blocks: [], hidden: true } : { ...previous, blocks: remaining })
    write(index, withRecoveryEvents(row, [
      ...(folds ? previous.recovery_events || [] : []),
      { type: 'pause', source: pause.source, ts: pausedAt },
      ...interruptions,
      { type: 'resume', reason: row.continuation_reason, ts: row.ts },
    ]))
  })
  return result === messages ? timeline : { ...timeline, messages: result }
}

/** Group recovery history for display around `fold`, the ordinary activity
 * folding into tool stretches. Helpers a restart interrupted are lifted out
 * first so they join the restart card instead of a tool stretch; everything
 * else folds exactly as it would without grouping, and only then does a pause
 * join its resume where nothing is left between them. If a pause cannot join,
 * its helpers go back and fold like any other activity. Neither stored rows
 * nor activity are rewritten. */
export function combineRecoveryHistory(timeline, fold = projected => projected) {
  let helpers = restartHelpers(timeline)
  for (;;) {
    const joined = new Set()
    const drop = new Set([...helpers.values()].flatMap(notes => [...notes]))
    const combined = combineFolded(fold(withoutNotes(timeline, drop)), helpers, joined)
    if (joined.size === helpers.size) return combined
    helpers = new Map([...helpers].filter(([index]) => joined.has(index)))
  }
}

/** A visible transcript row authored by the owner, excluding product events
 * that retain role=user only because the provider receives `continue`, and
 * added side questions, which the agent receives as context, not a request.
 * So neither is resent from ↑ history, copied as the owner's words, or read
 * as the start of a turn. */
export function isOwnerUserMessage(message) {
  return !!message
    && message.role === 'user'
    && !message.hidden
    && !isContinuationMessage(message)
    && !isSideQuestionMessage(message)
}

/** The complete, contiguous batch of owner rows that reached the provider as
 * one input, or null for an ordinary row or an incomplete marker. */
export function ownerMessageBatch(messages, index) {
  const batch = messages[index]?.provider_batch
  if (!isOwnerUserMessage(messages[index]) || !batch?.id
      || !Number.isInteger(batch.index) || !(batch.count > 1)) return null
  const start = index - batch.index
  const end = start + batch.count - 1
  if (start < 0 || end >= messages.length) return null
  const complete = messages.slice(start, end + 1).every((member, i) => (
    isOwnerUserMessage(member)
    && member.provider_batch?.id === batch.id
    && member.provider_batch?.index === i
    && member.provider_batch?.count === batch.count
  ))
  return complete ? { start, end, first: batch.index === 0 } : null
}

const combinedOwnerMessages = new WeakMap()

/** One provider submission is one visible owner message, even when the
 * durable transcript retains its independently addressable source rows. The
 * result is reused while the member rows are unchanged, so a memoized bubble
 * does not re-render on every streaming tick. */
export function combineOwnerMessagesForDisplay(messages) {
  if (!Array.isArray(messages) || messages.length === 0) return null
  if (messages.length === 1) return messages[0]
  const cached = combinedOwnerMessages.get(messages[0])
  if (cached?.members.length === messages.length
      && cached.members.every((member, i) => member === messages[i])) {
    return cached.combined
  }
  const attachments = messages.flatMap(message => message.attachments || [])
  // `segments` keeps each original message's visible text so the bubble can
  // mark the boundaries; `content` stays the joined text copy reads.
  const segments = messages
    .map(message => stripAugmentation(String(message.content || '')).trim())
    .filter(Boolean)
  const combined = {
    ...messages[0],
    content: segments.join('\n\n'),
    segments,
    ...(attachments.length ? { attachments } : {}),
  }
  combinedOwnerMessages.set(messages[0], { members: [...messages], combined })
  return combined
}

/**
 * A row that opens a new turn after an assistant partial: an owner message OR a
 * continuation marker. The auto-resume "Resumed automatically" card is a
 * role=user / kind=continuation row, so it IS a real turn boundary here even
 * though isOwnerUserMessage excludes it for authorship purposes. The mount
 * bridge that mirrors a kept partial must release once such a row follows it,
 * otherwise a resumed turn renders above the pre-pause block it superseded. */
export function startsFollowingTurn(message) {
  return isOwnerUserMessage(message) || isContinuationMessage(message)
}

export function stripInternalUserMessageFields(raw) {
  if (!raw) return null
  // KEEP `cid` — it is now the durable row identity and must survive the
  // strip that prepares a server row for the transcript. Only the UI-only /
  // envelope fields are removed.
  const {
    queued: _q,
    position: _p,
    _consumed_cids: _ccids,
    _messages: _msgs,
    _agent_content: _agentContent,
    ...msg
  } = raw
  return msg
}

export function startedMessagesFromResponse(result) {
  if (!result?.message) return null
  if (Array.isArray(result.message._messages)
      && result.message._messages.length > 0) {
    return result.message._messages
      .map(stripInternalUserMessageFields)
      .filter(Boolean)
  }
  const msg = stripInternalUserMessageFields(result.message)
  return msg ? [msg] : null
}

export function continuationRowsFromPromotedMessage(promotedMessage, localPromoted) {
  return startedMessagesFromResponse({ message: promotedMessage || localPromoted }) || []
}

export function serverSnapshotBehindLocal(serverMsgs, localMsgs) {
  if (!Array.isArray(localMsgs) || localMsgs.length === 0) return false
  if (!Array.isArray(serverMsgs)) return false
  if (serverMsgs.length > localMsgs.length) return false

  const serverTs = new Set(serverMsgs.map(m => m?.ts).filter(v => v != null))
  return localMsgs.some(m => {
    if (m?.ts == null || serverTs.has(m.ts)) return false
    return m.optimistic === true || m.queued === true || m.serverTs === false
  })
}

/** The floating jump-to-latest control (contract R5a) shows only while the
 * reader holds a position away from the physical tail, and yields to any
 * visible attention nudge — a nudge navigates to the same tail with strictly
 * more context, so stacking both would be two controls for one action. */
export function jumpToLatestShown({
  awayFromTail = false,
  questionNudgeShown = false,
  blockNudgeShown = false,
  resumeNudgeShown = false,
} = {}) {
  return !!awayFromTail && !questionNudgeShown && !blockNudgeShown && !resumeNudgeShown
}

export function canFastForwardQueue(pendingMessages, turnActive) {
  return !!turnActive
    && Array.isArray(pendingMessages)
    && pendingMessages.length > 0
    && pendingMessages.every(m => typeof m?.ts === 'number' && m.serverTs === true)
}

/** A foreground lifecycle event should freeze a live reader position only when
 * it represents an actual return. The browser's initial non-BFCache `pageshow`
 * can land after a very fast first send; treating that startup event as a
 * return retires the brand-new PIN_USER_MSG into ANCHOR_AT before its reserved
 * reply room fills. A persisted pageshow, visible visibilitychange, and online
 * recovery are genuine return edges. */
export function shouldFreezeStreamingReturn({
  eventType,
  pagePersisted = false,
  visibilityState = 'visible',
  turnActive = false,
} = {}) {
  if (!turnActive) return false
  if (visibilityState && visibilityState !== 'visible') return false
  if (eventType === 'pageshow' && !pagePersisted) return false
  return true
}

// An in-process AskUserQuestion answer resumes the assistant turn that owns
// the card. Only the recovery path (the original runner disappeared after the
// card was persisted) starts a distinct hidden continuation. ChatView uses
// this boundary to decide whether the active DB/live bridge still owns the
// next stream promotion.
export function answerTurnDisposition(response) {
  if (response?.answer_turn === 'same') return 'same'
  if (response?.answer_turn === 'queued') return 'queued'
  if (response?.answer_turn === 'new') return 'new'
  return 'unknown'
}

export function answerKeepsCurrentTurn(response) {
  // A fast approval answer queues a subsequent turn. Preserve the current
  // streamed row until the ordinary queued-turn promotion seals it; do not
  // append its hidden answer or retire the bridge before that boundary.
  const disposition = answerTurnDisposition(response)
  return disposition === 'same' || disposition === 'queued'
}

/**
 * A running turn normally owns a live replay stream. An unanswered owner
 * question is a protocol barrier: no assistant output can arrive before the
 * answer, while replaying the entire pre-question event log would only rebuild
 * settled history beside the durable card. Keep that pause on the compact DB
 * surface; the answer transport attaches before the runner continues.
 */
export function shouldAttachRunningStream({
  running,
  pendingQuestionId,
} = {}) {
  return !!running && !pendingQuestionId
}

/**
 * A running persisted frame holds an explicit stream catch-up phase while its
 * replay attaches, so the transcript is presented before reconciliation ends.
 * A detached window defers its stream, so no catch-up will arrive to end that
 * phase: it is ready at once.
 */
export function settledEntryPhase({
  attachesToStream = false,
  detached = false,
} = {}) {
  return attachesToStream && !detached ? 'stream-catchup' : 'ready'
}

/**
 * An accepted detail projection owns whether this pane has a stream. A
 * completed run and a parked owner question both release a failed transport;
 * a local Start or Stop remains authoritative until its own boundary settles.
 */
export function shouldRetireStreamForRuntime({
  runtimeRunning = false,
  pendingQuestionId = null,
  stopInFlight = false,
  localStartInFlight = false,
} = {}) {
  return !shouldAttachRunningStream({
    running: runtimeRunning,
    pendingQuestionId,
  }) && !stopInFlight && !localStartInFlight
}

/**
 * A fresh runtime verdict may repair a mounted pane whose stream exhausted
 * during a server restart. Let the stream hook's bounded retry owner finish
 * first; once it has exhausted, restart that owner rather than bypassing its
 * counters with another parallel reconnect.
 */
export function shouldRepairRuntimeStream({
  running,
  pendingQuestionId,
  isStreaming = false,
  connectionError = null,
} = {}) {
  if (
    isStreaming
    || !shouldAttachRunningStream({ running, pendingQuestionId })
  ) return false
  return connectionError !== 'retrying'
}

/**
 * Whether the chat stream is demonstrably delivering: it already carries run,
 * question, steer, and queue-promotion events, so the active-turn runtime read
 * can drop to a slow safety cadence. "Demonstrably" means a body read
 * (keepalives included) within one server keepalive (30 s) plus grace. A
 * half-open socket can stay `isStreaming` with no error indefinitely, and then
 * the fast runtime read is its only recovery.
 */
export const RUNTIME_SAFETY_POLL_MS = 15_000
export const RUNTIME_STREAM_FRESH_MS = 35_000

export function runtimeStreamDelivering({
  isStreaming, connectionError, lastReadAt, now = Date.now(),
}) {
  return Boolean(isStreaming && !connectionError && lastReadAt > 0
    && now - lastReadAt < RUNTIME_STREAM_FRESH_MS)
}

export function runtimeSnapshot(value = {}) {
  const revision = value.runtime_revision ?? value.runtimeRevision
  if (!Number.isSafeInteger(revision) || revision < 0) return null
  const runId = value.run_id ?? value.runId ?? null
  const status = value.running
    ? 'running'
    : (value.run_status ?? value.runStatus ?? null)
  return {
    revision,
    runId: typeof runId === 'string' && runId ? runId : null,
    status: typeof status === 'string' && status ? status : null,
  }
}

/**
 * Order every HTTP runtime projection by the database-owned lifecycle cursor.
 * A response captured before a newer run transition cannot overwrite that
 * transition merely because it arrived later in the browser.
 */
export function runtimeSnapshotTransition(current, incoming) {
  const next = runtimeSnapshot(incoming)
  if (!next) return { adopt: false, settled: false, next: current || null }
  if (current && next.revision < current.revision) {
    return { adopt: false, settled: false, next: current }
  }
  const settled = !!current
    && current.status === 'running'
    && current.runId === next.runId
    && next.status !== 'running'
  return { adopt: true, settled, next }
}

/** Retire only a cold restored prefix proven older than the durable card. */
export function shouldRetireRestoredQuestionSnapshot({
  isStreaming = false,
  messages,
  streamItems,
  pendingQuestionId,
} = {}) {
  if (isStreaming || !Array.isArray(streamItems) || streamItems.length === 0) {
    return false
  }
  if (!hasPendingQuestionMessage(messages, pendingQuestionId)) return false
  return !streamItems.some(item => (
    item?.type === 'question'
    && item.question_id === pendingQuestionId
    && !item.answers
  ))
}

/**
 * A settled runtime verdict retires Shell's drawer streaming marker even when
 * the terminal chat_run_finished event was missed. Owner-input handoffs and
 * queued work are NOT settled: the run's marker must survive them, so this
 * guard excludes any owner-input card or queue. The optimistic send window is
 * excluded the same way shouldRecoverSettledRuntime excludes it — an in-flight
 * local start, a Stop, or a still-live stream owns the turn locally.
 */
export function shouldRetireSettledRunMarker({
  runtimeRunning = false,
  pendingCount = 0,
  pendingQuestionId = null,
  streamStillActive = false,
  stopInFlight = false,
  localStartInFlight = false,
} = {}) {
  return runtimeRunning === false
    && pendingCount === 0
    && pendingQuestionId == null
    && !streamStillActive
    && !stopInFlight
    && !localStartInFlight
}

/**
 * A durable running -> idle transition settles a live transport that missed
 * its terminal event. Requiring the prior server-running observation avoids
 * mistaking the short optimistic send window (before StartTurn is persisted)
 * for a completed turn.
 */
export function shouldRecoverSettledRuntime({
  settledRun = false,
  runtimeRunId = null,
  runtimeRunning = false,
  pendingCount = 0,
  streamStillActive = false,
  stopInFlight = false,
  localStartInFlight = false,
} = {}) {
  return !!settledRun
    && !!runtimeRunId
    && runtimeRunning === false
    && pendingCount === 0
    && !!streamStillActive
    && !stopInFlight
    && !localStartInFlight
}

/**
 * How a runtime read reconciles a cached transcript it proved stale. An
 * attached window re-reads the detail page, which applies the runtime state
 * with it. A window detached from the latest message cannot take that page
 * under the reader, so it defers the transcript until it attaches and applies
 * the runtime read itself: a run that finished unseen still clears Stop and
 * publishes the queue and question state.
 */
export function runtimeTranscriptReconcile({ transcriptStale = false, detached = false } = {}) {
  if (!transcriptStale) return 'current'
  return detached ? 'defer' : 'refetch'
}

/**
 * Do not let an idle response captured before a local start/stop/stream
 * transition retire that transition's assistant owner. A running response has
 * crossed StartTurn's atomic boundary and is safe to adopt; an explicit
 * authoritative transcript refresh is safe for the same reason.
 *
 * A read that left the server before a steer cut or a new run can arrive after
 * the live stream has already moved to a newer answer. It then names an answer
 * the transcript has already saved. While a live stream names a different
 * answer, that saved answer cannot be the running one, whatever else is true.
 */
export function shouldAdoptRuntimeAssistantOwner({
  runtimeRunning = false,
  localAuthoritative = false,
  authoritativeRefresh = false,
  runtimeOwner,
  liveOwner,
  messages = [],
} = {}) {
  const owner = String(runtimeOwner)
  const superseded = !!runtimeOwner && !!liveOwner && owner !== String(liveOwner)
    && messages.some(message => message?.role === 'assistant' && String(message.id) === owner)
  return !superseded && (!!authoritativeRefresh || !!runtimeRunning || !localAuthoritative)
}

/**
 * The runtime endpoint deliberately omits transcript blocks, but an open
 * question is only actionable when its durable card is in the mounted
 * transcript. A runtime marker without that card means a live viewer missed
 * the question event and must refresh the compact detail page.
 */
export function pendingQuestionIsHydrated(messages, pendingQuestionId) {
  if (!pendingQuestionId || !Array.isArray(messages)) return false
  return messages.some(message => message?.role === 'assistant'
    && (message.blocks || []).some(block => (
      block?.type === 'question'
      && block.question_id === pendingQuestionId
      && !block.answers
    )))
}

function coldBlockRenderCost(block) {
  if (block?.type !== 'text') return 1
  // Markdown reports create work roughly in proportion to their source size,
  // not merely their block count. Weight long prose so one helper report does
  // not consume an entire supposedly-small frame by itself.
  return Math.max(1, Math.ceil(String(block.content || '').length / 4000))
}

function coldPresentationChunks(blocks) {
  const entries = blocks.map(item => ({ item }))
  return groupActivityRuns(entries).map(node => {
    if (node.group) {
      return {
        blocks: node.group.map(entry => entry.item),
        // MsgContent presents one contiguous thinking/tool run as one collapsed
        // ActivityStretch. Preparing every private entry as its own frame made
        // the scheduler repeat the same growing group dozens of times before
        // revealing a surface that contains only one row.
        cost: 1,
      }
    }
    const block = node.single.item
    return { blocks: [block], cost: coldBlockRenderCost(block) }
  })
}

/**
 * Build prefix-complete frames for a pathological cold transcript commit.
 *
 * The view stays hidden until the caller commits the final frame, so these are
 * not partial product states. Each frame only appends blocks/messages; stable
 * keys let React retain markdown and disclosure DOM already prepared by the
 * prior frame. Ordinary chats return the original array as their sole frame.
 */
export function coldTranscriptRenderFrames(
  messages,
  { minCost = 80, frameBudget = 4 } = {},
) {
  if (!Array.isArray(messages) || messages.length === 0) return [messages || []]

  const totalCost = messages.reduce((sum, message) => {
    const blocks = Array.isArray(message?.blocks) ? message.blocks : []
    return sum + (blocks.length > 0
      ? coldPresentationChunks(blocks)
        .reduce((chunkSum, chunk) => chunkSum + chunk.cost, 0)
      : 1)
  }, 0)
  if (totalCost < minCost) return [messages]

  const frames = []
  const completeMessages = []
  let frameCost = 0
  for (const message of messages) {
    const blocks = Array.isArray(message?.blocks) ? message.blocks : []
    if (blocks.length === 0) {
      completeMessages.push(message)
      continue
    }

    const visibleBlocks = []
    const publish = partialBlock => {
      frames.push([
        ...completeMessages,
        {
          ...message,
          blocks: partialBlock
            ? [...visibleBlocks, partialBlock]
            : [...visibleBlocks],
        },
      ])
    }

    for (const chunk of coldPresentationChunks(blocks)) {
      const blockCost = chunk.cost
      let consumed = 0
      while (consumed < blockCost) {
        const take = Math.min(
          frameBudget - frameCost,
          blockCost - consumed,
        )
        consumed += take
        frameCost += take
        const complete = consumed === blockCost
        const partialBlock = complete || chunk.blocks.length !== 1
          ? null
          : { ...chunk.blocks[0], _coldRenderFraction: consumed / blockCost }
        if (complete) visibleBlocks.push(...chunk.blocks)
        if (frameCost === frameBudget) {
          publish(partialBlock)
          frameCost = 0
        }
      }
    }
    completeMessages.push(message)
  }

  if (frameCost > 0) frames.push([...completeMessages])

  // The terminal commit must use the authoritative objects, not a last-message
  // clone manufactured by the render plan. This keeps cache/view identity and
  // the transcript state owner's equivalence checks aligned after reveal.
  if (frames.length === 0) return [messages]
  frames[frames.length - 1] = messages
  return frames
}

export function systemEventForChat(event, chatId) {
  if (!event || chatId === null || chatId === undefined || chatId === '') {
    return event
  }
  return { ...event, chatId }
}

export function stopRequestSucceeded({ responseOk, data = null, fetchFailed = false }) {
  if (fetchFailed) return false
  if (!responseOk) return false
  if (data && data.stopped === false) return false
  return true
}

export function stopConfirmedIdle({
  stopSucceeded,
  confirmRunning,
  confirmFailed = false,
}) {
  if (!stopSucceeded) return false
  if (confirmFailed) return false
  return confirmRunning === false
}

export function shouldRetryStopAfterConfirm({
  requestSucceeded,
  confirmRunning,
  confirmFailed = false,
}) {
  return !!requestSucceeded && !confirmFailed && confirmRunning === true
}
