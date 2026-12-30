/*
 * Pure helpers for turning live stream items into durable assistant
 * messages. ChatView owns when promotion happens; this file owns how a
 * stream becomes blocks/content and how an in-flight DB partial is replaced.
 */

import { assistantAnchorKey } from '../../lib/chatDetailCache.js'
import { startsFollowingTurn } from './chatRuntimeState.js'
import { questionKey } from './questionKey.js'
import { assistantReplyRoot } from './steerContinuity.js'


/** Whether a regenerable stream snapshot is owned by the server's current
 * assistant row. An absent server owner keeps the rolling-data fallback; once
 * an owner is known, an unidentified or differently identified snapshot must
 * never rewrite history. */
export function assistantStreamBelongsToActiveMessage(
  streamAssistantMessageId,
  activeAssistantMessageId,
) {
  if (!activeAssistantMessageId) return true
  if (!streamAssistantMessageId) return false
  return String(streamAssistantMessageId) === String(activeAssistantMessageId)
}

export function streamItemToBlock(item, { finalize = true } = {}) {
  if (item.type === 'text') return { type: 'text', content: item.content }
  if (item.type === 'thinking') {
    // The active renderer needs the runner-clock anchors for its live timer.
    // Promotion deliberately strips those client-only fields and keeps only
    // the durable duration.
    if (!finalize) return { ...item }
    return {
      type: 'thinking',
      content: item.content,
      ...(item.thinking_id ? { thinking_id: item.thinking_id } : {}),
      ...(item.thinking_deferred ? {
        thinking_deferred: true,
        thinking_revision: item.thinking_revision,
        // Reaching final promotion is the client-side completion boundary for
        // this assistant turn. Surface it to an already-open lazy disclosure
        // without polling or fetching the full trace in the background.
        thinking_complete: true,
      } : {}),
      ...(Number.isFinite(item.duration_ms)
        ? { duration_ms: item.duration_ms }
        : {}),
    }
  }
  if (item.type === 'question') {
    return {
      type: 'question',
      questions: item.questions,
      ...(item.question_id ? { question_id: item.question_id } : {}),
      ...(item.answers ? { answers: item.answers } : {}),
      ...(item.platform_action ? { platform_action: item.platform_action } : {}),
      ...(item.key_request ? { key_request: item.key_request } : {}),
      ...(item.message ? { message: item.message } : {}),
    }
  }
  if (item.type === 'secure_input') return { ...item }
  if (item.type === 'work') return { type: 'work', ...(item.minor ? { minor: true } : {}) }
  if (item.type === 'error') {
    // Carry the whitelisted extras (resumable drives the one-tap Resume; the
    // single `pause` descriptor — {kind, resets_at?} — drives the calm "Paused"
    // family and the live provider-limit "resets at …" card) so a promoted
    // stream error renders identically to its persisted DB twin.
    return {
      type: 'error',
      message: item.message,
      ...(item.resumable ? { resumable: true } : {}),
      ...(item.pause ? { pause: item.pause } : {}),
    }
  }
  if (item.type === 'context_compaction') {
    return {
      type: 'context_compaction',
      ...(!finalize && item.status ? { status: item.status } : {}),
      ...(item.provider ? { provider: item.provider } : {}),
      ...(item.trigger ? { trigger: item.trigger } : {}),
    }
  }
  const status = finalize && item.status === 'running' ? 'done' : item.status
  return { type: 'tool', ...item, status }
}


// One key namespace for the active answer, regardless of whether its blocks
// came from the DB partial or streamItemsToAssistantPayload. Tools use their
// protocol identity when available; every legacy/tokenless block falls back to
// its ordinal. Keeping this helper source-agnostic is what lets React preserve
// ToolBlock state and markdown/image DOM across the source switch.
export function assistantBlockKey(block, index) {
  if (block?.type === 'tool') return block.tool_use_id ?? `t-${index}`
  if (block?.type === 'thinking') return block.thinking_id ?? index
  return index
}


function normalizeMirrorText(value) {
  return String(value || '').replace(/\s+/g, ' ').trim()
}

export function assistantMessageText(msg) {
  if (!msg) return ''
  if (Array.isArray(msg.blocks) && msg.blocks.length > 0) {
    return msg.blocks
      .filter(b => b?.type === 'text')
      .map(b => b.content || '')
      .filter(Boolean)
      .join('\n\n')
  }
  return msg.content || ''
}

function sameToolBlock(a, b) {
  if (a?.tool !== b?.tool) return false
  const sameStatus = a?.status === b?.status
    || (a?.status === 'done' && b?.status === 'running')
    || (a?.status === 'running' && b?.status === 'done')
  if (!sameStatus) return false
  if ((a?.input || '') !== (b?.input || '')) return false
  if ((a?.output || '') !== (b?.output || '')) return false
  if ((a?.name || '') !== (b?.name || '')) return false
  return true
}

function thinkingBlockCovers(candidate, baseline) {
  if (candidate?.thinking_id && baseline?.thinking_id
      && candidate.thinking_id !== baseline.thinking_id) return false
  if (candidate?.thinking_deferred || baseline?.thinking_deferred) {
    const candidateRevision = Number(candidate?.thinking_revision)
      || String(candidate?.content || '').length
    const baselineRevision = Number(baseline?.thinking_revision)
      || String(baseline?.content || '').length
    return candidateRevision >= baselineRevision
  }
  return normalizeMirrorText(candidate?.content)
    .startsWith(normalizeMirrorText(baseline?.content))
}

function streamBlocksCoverMessageBlocks(msgBlocks, streamBlocks) {
  if (!Array.isArray(msgBlocks) || msgBlocks.length === 0) return true
  if (!Array.isArray(streamBlocks) || streamBlocks.length < msgBlocks.length) return false
  for (let i = 0; i < msgBlocks.length; i++) {
    const msgBlock = msgBlocks[i]
    const streamBlock = streamBlocks[i]
    if (!msgBlock || !streamBlock || msgBlock.type !== streamBlock.type) return false
    if (msgBlock.type === 'text') {
      const msgText = normalizeMirrorText(msgBlock.content)
      const streamText = normalizeMirrorText(streamBlock.content)
      if (msgText && !streamText.startsWith(msgText)) return false
    } else if (msgBlock.type === 'tool') {
      if (!sameToolBlock(msgBlock, streamBlock)) return false
    } else if (msgBlock.type === 'question') {
      if (questionKey(msgBlock) !== questionKey(streamBlock)) return false
    } else if (msgBlock.type === 'thinking') {
      if (!thinkingBlockCovers(streamBlock, msgBlock)) return false
    } else if (msgBlock.type === 'error') {
      if ((msgBlock.message || '') !== (streamBlock.message || '')) return false
    } else if (msgBlock.type === 'context_compaction') {
      if ((msgBlock.provider || '') !== (streamBlock.provider || '')) return false
      if ((msgBlock.trigger || '') !== (streamBlock.trigger || '')) return false
    } else if (msgBlock.type !== 'work') {
      return false
    }
  }
  return true
}

function blockWeight(block) {
  if (!block) return 0
  if (block.type === 'text' || block.type === 'thinking') {
    return block.thinking_deferred
      ? 40
      : normalizeMirrorText(block.content).length
  }
  if (block.type === 'tool') {
    return 40
      + normalizeMirrorText(block.tool).length
      + normalizeMirrorText(block.input).length
      + normalizeMirrorText(block.output).length
  }
  if (block.type === 'question') {
    return 40
      + (Array.isArray(block.questions)
        ? block.questions.map(q => normalizeMirrorText(q?.question || q?.text)).join(' ').length
        : 0)
      + (block.answers ? 20 : 0)
  }
  if (block.type === 'error') return 40 + normalizeMirrorText(block.message).length
  if (block.type === 'context_compaction' || block.type === 'work') return 20
  return 0
}

function surfaceWeight({ content, blocks }) {
  const blockTotal = Array.isArray(blocks)
    ? blocks.reduce((sum, block) => sum + blockWeight(block), 0)
    : 0
  return normalizeMirrorText(content).length + blockTotal
}

function firstMeaningfulBlock(blocks) {
  if (!Array.isArray(blocks)) return null
  return blocks.find(block => {
    if (!block) return false
    if (block.type === 'text' || block.type === 'thinking') {
      if (block.type === 'thinking' && block.thinking_deferred) return true
      return !!normalizeMirrorText(block.content)
    }
    return true
  }) || null
}

function blocksLookLikeSameTurn(a, b) {
  if (!a || !b || a.type !== b.type) return false
  if (a.type === 'text' || a.type === 'thinking') {
    const aText = normalizeMirrorText(a.content)
    const bText = normalizeMirrorText(b.content)
    return !!(aText && bText && (aText.startsWith(bText) || bText.startsWith(aText)))
  }
  if (a.type === 'tool') return !!(a.tool && a.tool === b.tool)
  if (a.type === 'question') return questionKey(a) === questionKey(b)
  if (a.type === 'error') return (a.message || '') === (b.message || '')
  if (a.type === 'work') return true
  if (a.type === 'context_compaction') {
    return (a.provider || '') === (b.provider || '')
      && (a.trigger || '') === (b.trigger || '')
  }
  return false
}

function assistantSurfacesLookRelated(msg, streamPayload) {
  const msgText = normalizeMirrorText(assistantMessageText(msg))
  const streamText = normalizeMirrorText(streamPayload.content)
  if (msgText && streamText) {
    if (msgText.startsWith(streamText) || streamText.startsWith(msgText)) {
      return true
    }
    // Allow a small amount of metadata drift around the same opening prose.
    // This is deliberately a prefix-only heuristic: unrelated turns often
    // share generic words later in the paragraph, but a long shared opener is
    // a strong signal that the DB partial and replay stream are the same turn.
    const n = Math.min(msgText.length, streamText.length, 48)
    if (n >= 24 && msgText.slice(0, n) === streamText.slice(0, n)) {
      return true
    }
  }

  const msgBlocks = Array.isArray(msg?.blocks) ? msg.blocks.filter(Boolean) : []
  const streamBlocks = Array.isArray(streamPayload?.blocks) ? streamPayload.blocks.filter(Boolean) : []
  return blocksLookLikeSameTurn(
    firstMeaningfulBlock(msgBlocks),
    firstMeaningfulBlock(streamBlocks),
  )
}

export function assistantStreamCoversMessage(msg, items) {
  if (!msg || msg.role !== 'assistant') return false
  if (!Array.isArray(items) || items.length === 0) return false
  const streamPayload = streamItemsToAssistantPayload(items)
  const msgText = normalizeMirrorText(assistantMessageText(msg))
  const streamText = normalizeMirrorText(streamPayload.content)
  if (msgText && !streamText.startsWith(msgText)) return false
  const msgBlocks = Array.isArray(msg.blocks) ? msg.blocks.filter(Boolean) : []
  if (!streamBlocksCoverMessageBlocks(msgBlocks, streamPayload.blocks.filter(Boolean))) return false
  return !!streamText || msgBlocks.length > 0
}

export function messageCoversAssistantStream(msg, items) {
  if (!msg || msg.role !== 'assistant') return false
  if (!Array.isArray(items) || items.length === 0) return false
  const streamPayload = streamItemsToAssistantPayload(items)
  const msgText = normalizeMirrorText(assistantMessageText(msg))
  const streamText = normalizeMirrorText(streamPayload.content)
  if (streamText && !msgText.startsWith(streamText)) return false
  const msgBlocks = Array.isArray(msg.blocks) ? msg.blocks.filter(Boolean) : []
  const streamBlocks = streamPayload.blocks.filter(Boolean)
  if (msgBlocks.length < streamBlocks.length) return false
  return streamBlocks.every((block, i) => {
    const msgBlock = msgBlocks[i]
    if (!msgBlock || msgBlock.type !== block.type) return false
    if (block.type === 'text') return normalizeMirrorText(msgBlock.content).startsWith(normalizeMirrorText(block.content))
    if (block.type === 'thinking') {
      return thinkingBlockCovers(msgBlock, block)
    }
    if (block.type === 'tool') return sameToolBlock(msgBlock, block)
    if (block.type === 'question') return questionKey(msgBlock) === questionKey(block)
    if (block.type === 'error') return (msgBlock.message || '') === (block.message || '')
    if (block.type === 'context_compaction') {
      return (msgBlock.provider || '') === (block.provider || '')
        && (msgBlock.trigger || '') === (block.trigger || '')
    }
    return block.type === 'work'
  })
}

export function chooseActiveAssistantSurface(msg, items) {
  if (!msg || msg.role !== 'assistant' || !Array.isArray(items) || items.length === 0) {
    return { hideMessage: false, suppressStream: false }
  }

  if (assistantStreamCoversMessage(msg, items)) {
    return { hideMessage: true, suppressStream: false }
  }
  if (messageCoversAssistantStream(msg, items)) {
    return { hideMessage: false, suppressStream: true }
  }

  const streamPayload = streamItemsToAssistantPayload(items)
  if (!assistantSurfacesLookRelated(msg, streamPayload)) {
    return { hideMessage: false, suppressStream: false }
  }

  // Interaction identity outranks render-weight heuristics. A durable question
  // missing from an otherwise related live surface proves that surface is an
  // older prefix; raw tool metadata must never hide the actionable/answered
  // card. When the stream carries the same question, normal coverage/weight
  // rules remain free to select newer parallel output.
  const streamQuestionKeys = new Set(
    streamPayload.blocks
      .filter(block => block?.type === 'question')
      .map(questionKey),
  )
  const streamMissesDurableQuestion = (msg.blocks || []).some(block => (
    block?.type === 'question'
    && !streamQuestionKeys.has(questionKey(block))
  ))
  if (streamMissesDurableQuestion) {
    return { hideMessage: false, suppressStream: true }
  }

  // Compact durable messages deliberately collapse thinking/tool runs into
  // activity blocks, so their block arrays cannot prove ordinary prefix
  // coverage against the detailed replay stream. Visible assistant prose is
  // still monotonic: when one related surface strictly extends the other's
  // text, keep the longer answer instead of letting private activity weight
  // hide a saved final paragraph behind a stale live replay.
  const msgText = normalizeMirrorText(assistantMessageText(msg))
  const streamText = normalizeMirrorText(streamPayload.content)
  if (msgText && streamText && msgText.length !== streamText.length) {
    if (msgText.startsWith(streamText)) {
      return { hideMessage: false, suppressStream: true }
    }
    if (streamText.startsWith(msgText)) {
      return { hideMessage: true, suppressStream: false }
    }
  }

  const msgPayload = {
    content: assistantMessageText(msg),
    blocks: Array.isArray(msg.blocks) ? msg.blocks.filter(Boolean) : [],
  }
  if (surfaceWeight(streamPayload) >= surfaceWeight(msgPayload)) {
    return { hideMessage: true, suppressStream: false }
  }
  return { hideMessage: false, suppressStream: true }
}


// Decide whether an existing DB assistant row belongs in the stable active
// shell. A captured bridge does while the live payload is empty or proves it
// is the same answer; an unrelated payload releases a stale cached bridge and
// falls through to the actual trailing partial. A trailing assistant stays in
// the shell while the active turn has no live items, then remains there only
// if surface selection relates it to the returning stream. This closes the
// empty→nonempty reconnect/question gap without swallowing an unrelated
// completed assistant from the previous turn.
export function chooseActiveAssistantMirrorIndex({
  bridgeMsgIdx,
  trailingAssistantPartialIdx,
  bridgeFollowedByNewTurn = false,
  hasLivePayload,
  bridgeSurface,
  surface,
}) {
  if (bridgeMsgIdx >= 0 && !bridgeFollowedByNewTurn) {
    // The mount bridge is captured before the authoritative chat fetch can
    // refresh an in-memory cache. If a new turn starts in that window, the
    // captured row can be the COMPLETED answer from the previous turn. Never
    // suppress it merely because its timestamp was once a bridge candidate:
    // once live payload exists, the payload must prove that the row is the
    // same answer. Otherwise fall through to the actual trailing DB partial
    // (if any) or render the new stream on its own.
    if (!hasLivePayload
        || bridgeSurface?.hideMessage
        || bridgeSurface?.suppressStream) {
      return bridgeMsgIdx
    }
  }
  if (trailingAssistantPartialIdx < 0) return -1
  if (!hasLivePayload) return trailingAssistantPartialIdx
  return surface?.hideMessage || surface?.suppressStream
    ? trailingAssistantPartialIdx
    : -1
}


// The first mounted active row owns the scroll-anchor key for its lifetime.
// DB-first bridge answers seed from the durable row; live-first answers seed
// from the absolute transcript position their durable row will occupy. That
// positional alias remains available after persistence gives the row a server
// timestamp, so ANCHOR_AT survives terminal promotion instead of losing its
// target at exactly the moment final layout settles.
//
// A latch belongs to the answer it was made for (`ownerId`). A late runtime
// read can briefly name an older saved answer as active; reusing the live
// answer's key for that row would give two rows one React key, and React then
// keeps adding copies of the older answer on every render.
export function chooseActiveAssistantDataKey({
  latched,
  mirroredMsg,
  mirrorIndex,
  hasLivePayload,
  appendIndex,
  ownerId,
  ownerDisplayKey,
}) {
  const mirroredKey = mirroredMsg?.role === 'assistant' && !mirroredMsg.hidden
    ? (mirroredMsg.id || `${mirroredMsg.role}-${mirroredMsg.ts ?? mirrorIndex}`)
    : null
  // A latch made before the answer's id was known belongs to whichever answer is live.
  if (!latched?.key || !assistantStreamBelongsToActiveMessage(latched.ownerId || ownerId, ownerId)) {
    // An answer that already painted keeps the key it painted with.
    return ownerDisplayKey || mirroredKey || assistantAnchorKey(appendIndex)
  }
  // A DB-seeded key is valid only while that row still mirrors the active
  // answer. If surface selection releases it as unrelated, the restored
  // history row owns the durable key and the live answer needs a distinct
  // append-position anchor. A live-first latch is intentionally retained
  // when it later adopts a related DB mirror.
  if (latched.mirrorKey && latched.mirrorKey !== mirroredKey) {
    return mirroredKey || (hasLivePayload ? assistantAnchorKey(appendIndex) : latched.key)
  }
  return latched.key
}

export function findTrailingAssistantPartialIndex(messages) {
  if (!Array.isArray(messages)) return -1
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i]
    if (!msg || msg.hidden) continue
    return msg.role === 'assistant' ? i : -1
  }
  return -1
}


export function streamItemsToAssistantPayload(items, options) {
  const blocks = items.map(item => streamItemToBlock(item, options))
  const content = items
    .filter(i => i.type === 'text')
    .map(i => i.content)
    .filter(Boolean)
    // Text runs separated by tools/status updates are distinct assistant
    // blocks. Joining with '' collapses progress messages into "done.next";
    // preserve a paragraph break in the legacy content string while keeping
    // structured blocks unchanged.
    .join('\n\n')
  return { content, blocks }
}

// True when the live stream carries something worth sealing into its own
// assistant message. A steer can land before the assistant emitted any real
// output — the only buffered item is an empty or whitespace-only text token.
// Sealing that produces a stray empty assistant bubble sitting before the
// steered user row, which reads as an orphaned fragment. A single real token
// ("I ") IS renderable and stays; only the empty/whitespace case is dropped.
// A compaction still running is dropped at the seal (withoutCutOffCompaction).
// Any other non-text block (tool/question/error) is always renderable.
export function streamItemsHaveRenderableContent(items) {
  if (!Array.isArray(items) || items.length === 0) return false
  return items.some(item => {
    if (item?.type === 'text') return !!String(item.content || '').trim()
    return !isRunningCompaction(item)
  })
}

const isRunningCompaction = item => item?.type === 'context_compaction' && item.status === 'running'

/** A compaction the end of its reply cut off never took effect, so it leaves no
 *  marker; work after it proves it ended. Same rule as the saved reply
 *  (_drop_cut_off_compaction in events.py). */
function withoutCutOffCompaction(items) {
  const last = items.findLastIndex(item => item?.type !== 'error')
  return isRunningCompaction(items[last]) ? items.filter((_, index) => index !== last) : items
}

export function carryDurableBlockState(blocks, existingBlocks = []) {
  const existingAnswersByKey = new Map()
  const existingActionsByKey = new Map()
  const durableFiles = []
  for (const block of existingBlocks) {
    const answers = block?.answers
    if (
      block?.type === 'question'
      && answers
      && typeof answers === 'object'
      && Object.keys(answers).length > 0
    ) {
      existingAnswersByKey.set(questionKey(block), block.answers)
    }
    if (block?.type === 'question' && block.platform_action) {
      existingActionsByKey.set(questionKey(block), block.platform_action)
    }
    if (
      block?.type === 'generated_files'
      && Array.isArray(block.files)
    ) {
      durableFiles.push(...block.files)
    }
  }
  if (
    existingAnswersByKey.size === 0
    && existingActionsByKey.size === 0
    && durableFiles.length === 0
  ) return blocks

  let foundFilesBlock = false
  const carriedBlocks = blocks.map(block => {
    if (block.type === 'question') {
      const carried = existingAnswersByKey.get(questionKey(block))
      const action = existingActionsByKey.get(questionKey(block))
      // The mirrored DB answer is authoritative. A reconnect can replay an
      // older optimistic/non-empty answer as well as the original blank card;
      // neither may replace the answer that actually committed. Conversely an
      // empty saved map is still unanswered and must not erase newer live state.
      return carried || action
        ? {
            ...block,
            ...(carried ? { answers: carried } : {}),
            ...(action ? { platform_action: action } : {}),
          }
        : block
    }
    if (block.type === 'generated_files') {
      foundFilesBlock = true
      const live = Array.isArray(block.files) ? block.files : []
      const names = new Set(durableFiles.map(file => file.name))
      return {
        ...block,
        files: [
          ...durableFiles,
          ...live.filter(file => !names.has(file.name)),
        ],
      }
    }
    return block
  })
  return durableFiles.length > 0 && !foundFilesBlock
    ? [...carriedBlocks, { type: 'generated_files', files: durableFiles }]
    : carriedBlocks
}

export function findAssistantPromotionIndex(
  messages,
  { assistantMessageId = null, bridgeTs = null } = {},
) {
  const source = Array.isArray(messages) ? messages : []
  if (assistantMessageId) {
    const target = String(assistantMessageId)
    const exact = source.findIndex(message => (
      message?.role === 'assistant'
      && message.id != null
      && String(message.id) === target
    ))
    if (exact >= 0) return exact
  }
  if (bridgeTs == null) return -1
  const legacy = source.findIndex(message => (
    message?.role === 'assistant' && message.ts === bridgeTs
  ))
  if (legacy < 0) return -1
  if (!assistantMessageId) return legacy
  // Rolling activation may pair an id-capable stream with a cached pre-id
  // partial. Adopt it only while it is still the current turn. A durable id on
  // the row, or any later visible turn boundary, proves it is not this stream.
  if (source[legacy]?.id != null) return -1
  if (source.slice(legacy + 1).some(startsFollowingTurn)) return -1
  return legacy
}


/** `runEndedTs`, the final `done` event's run end time, is stamped on the
 *  promoted row as `run_ended_ts`, as a chat detail read would carry it. */
export function promoteAssistantStream(
  messages,
  { items, assistantMessageId = null, bridgeTs = null, runEndedTs = null },
) {
  if (!Array.isArray(items) || items.length === 0) return messages
  const kept = withoutCutOffCompaction(items)
  const { content, blocks } = streamItemsToAssistantPayload(kept)
  const ended = runEndedTs != null ? { run_ended_ts: runEndedTs } : {}
  // A message sent mid-run cuts one run into several rows, and the server
  // stamps its end on all of them. The earlier rows take it here too, or their
  // work reads as untimed until the chat is read again.
  const root = runEndedTs != null
    ? assistantReplyRoot({ role: 'assistant', id: assistantMessageId }) : null
  const withEnd = rows => root == null ? rows : rows.map(row => (
    assistantReplyRoot(row) === root ? { ...row, ...ended } : row
  ))

  const bridgeIdx = findAssistantPromotionIndex(messages, {
    assistantMessageId,
    bridgeTs,
  })
  const bridgedMsg = bridgeIdx >= 0 ? messages[bridgeIdx] : null

  // Nothing but a cut-off compaction: there is no reply to keep.
  if (kept.length === 0) return withEnd(messages.filter(row => row !== bridgedMsg))

  if (bridgedMsg) {
    const merged = {
      ...bridgedMsg,
      ...(assistantMessageId ? { id: assistantMessageId } : {}),
      content,
      blocks: carryDurableBlockState(blocks, bridgedMsg.blocks || []),
      ...ended,
    }
    return [
      ...withEnd(messages.slice(0, bridgeIdx)),
      merged,
      ...messages.slice(bridgeIdx + 1),
    ]
  }

  return [...withEnd(messages), {
    ...(assistantMessageId ? { id: assistantMessageId } : {}),
    role: 'assistant',
    content,
    blocks,
    ...ended,
  }]
}

/**
 * Promote one assistant turn and place the user/product rows that start its
 * continuation immediately after it.
 *
 * A restored live turn can bridge an assistant row that is no longer the
 * mounted transcript tail: newer local rows may already be visible while the
 * old stream replay catches up. Appending the continuation rows after that
 * suffix briefly tells the wrong story until the next detail refresh. Keep
 * the whole turn boundary in one list operation instead.
 */
export function promoteAssistantStreamWithFollowingMessages(
  messages,
  {
    items,
    assistantMessageId = null,
    bridgeTs = null,
    runEndedTs = null,
    followingMessages = [],
  },
) {
  const source = Array.isArray(messages) ? messages : []
  const bridgeIdx = findAssistantPromotionIndex(source, {
    assistantMessageId,
    bridgeTs,
  })
  const promoted = promoteAssistantStream(source, {
    items,
    assistantMessageId,
    bridgeTs,
    runEndedTs,
  })
  const batch = Array.isArray(followingMessages)
    ? followingMessages.filter(Boolean)
    : []
  if (batch.length === 0) return promoted

  const seenTs = new Set(promoted.map(m => m?.ts).filter(v => v != null))
  const unseen = batch.filter(message => {
    if (message.ts == null) return true
    if (seenTs.has(message.ts)) return false
    seenTs.add(message.ts)
    return true
  })
  if (unseen.length === 0) return promoted

  // With no bridge, promoteAssistantStream appends the completed assistant and
  // it is the boundary. With a bridge, preserve every newer local suffix row
  // but place the continuation before it.
  const newerRows = bridgeIdx >= 0 ? source.length - bridgeIdx - 1 : 0
  const insertAt = promoted.length - newerRows
  return [
    ...promoted.slice(0, insertAt),
    ...unseen,
    ...promoted.slice(insertAt),
  ]
}
