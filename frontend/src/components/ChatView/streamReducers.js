/**
 * Pure reducer helpers for useStreamConnection's question/tool SSE
 * dispatch. Extracted so the merge policy is unit-testable without
 * React (node --test imports this module directly).
 *
 * Why a question event must REPLACE a tool item: one AskUserQuestion
 * call arrives on the wire as TWO event families for the SAME tool
 * use. The runner translates the assistant tool_use block into
 * `tool_start` + `tool_input` BEFORE the SDK's can_use_tool callback
 * fires the `question` event, and after the user answers it emits
 * `tool_output` (the "Your questions have been answered: ..." echo)
 * + `tool_end` for that same block. Appending the question as a new
 * item therefore rendered the call twice during streaming — a
 * running "AskUserQuestion" tool block AND the question card — with
 * the answered echo popping in as a third state on the tool block.
 * The card is the canonical rendering; the tool item is its raw
 * twin and is absorbed in place (the card takes the tool item's
 * position, so nothing jumps).
 *
 * The persisted-history paths already merge question state by
 * identity (backend events.process_event coalesces by
 * question_block_key; ChatView's bridge promote carries answers by
 * questionKey). upsertQuestionItem applies the same keying to the
 * live stream so a re-delivered question event (catch-up replay,
 * partial re-emit) updates the existing card in place — including
 * keeping optimistically patched answers — instead of re-arming or
 * duplicating it.
 */
import { questionKey } from './questionKey.js'
import {
  MAX_MESSAGE_SOURCES,
  boundedMessageSource,
  enrichMessageSource,
} from './messageSources.js'
import { toolBlockFailed } from './toolResultFormat.js'
import { VIEWED_SNAPSHOT_NAME } from './toolImageResult.js'

// Tool names whose tool events describe an AskUserQuestion-style
// call: Claude's AskUserQuestion and Codex's request_user_input.
// Mirrors backend/app/tool_summaries.py's question-tool branch.
const QUESTION_TOOLS = new Set(['AskUserQuestion', 'request_user_input'])

/** Build the one live tool-block shape shared by every provider. */
export function startToolLifecycle(prev, event) {
  return [...prev, {
    type: 'tool',
    tool: event?.tool,
    input: event?.input || '',
    output: '',
    status: 'running',
    ...(event?.routine === true ? { routine: true } : {}),
    ...(event?.recall ? { recall: event.recall } : {}),
    ...(event?.app_activity ? { app_activity: event.app_activity } : {}),
    ...(event?.peer_message ? { peer_message: event.peer_message } : {}),
    ...(event?.edit_preview ? { edit_preview: event.edit_preview } : {}),
    ...(event?.tool_use_id ? { tool_use_id: event.tool_use_id } : {}),
  }]
}

/** Backfill a tool's final input and provider metadata through stable identity. */
export function attachToolInput(prev, event) {
  const updated = [...prev]
  let i = event?.tool_use_id
    ? updated.findIndex(
        block => block.type === 'tool' && block.tool_use_id === event.tool_use_id,
      )
    : -1
  if (i < 0 && event?.tool_use_id) {
    let candidate = -1
    for (let index = 0; index < updated.length; index += 1) {
      const block = updated[index]
      if (block.type !== 'tool' || block.status === 'done'
          || block.tool_use_id || block.input) continue
      if (candidate !== -1) {
        candidate = -1
        break
      }
      candidate = index
    }
    i = candidate
  } else if (i < 0) {
    i = updated.findIndex(block => block.type === 'tool' && !block.input)
  }
  if (i === -1) return prev
  updated[i] = {
    ...updated[i],
    input: event?.input || '',
    ...(event?.recall ? { recall: event.recall } : {}),
    ...(event?.app_activity ? { app_activity: event.app_activity } : {}),
    ...(event?.peer_message ? { peer_message: event.peer_message } : {}),
    ...(event?.edit_preview ? { edit_preview: event.edit_preview } : {}),
    ...(event?.tool_use_id && !updated[i].tool_use_id
      ? { tool_use_id: event.tool_use_id }
      : {}),
  }
  return updated
}

/**
 * Attach one skill-read receipt to the tool that performed it.
 *
 * Skill loads arrive as a side-band event after Read/Bash/Skill starts. Keeping
 * names on that owning tool makes repeated events idempotent and lets the
 * renderer present one calm, provider-neutral block while preserving the raw
 * tool details underneath. Mirrors backend/app/events.py exactly.
 */
export function applySkillLoaded(prev, event) {
  const skill = typeof event?.skill === 'string' ? event.skill.trim() : ''
  if (!skill) return prev

  const updated = [...prev]
  let target = event?.tool_use_id
    ? updated.findIndex(item => (
        item?.type === 'tool' && item.tool_use_id === event.tool_use_id
      ))
    : -1
  if (target === -1 && event?.tool_use_id) {
    const candidates = updated
      .map((item, index) => ({ item, index }))
      .filter(({ item }) => (
        item?.type === 'tool' && item.status !== 'done' && !item.tool_use_id
      ))
    if (candidates.length === 1) target = candidates[0].index
  } else if (target === -1) {
    for (let i = updated.length - 1; i >= 0; i -= 1) {
      if (updated[i]?.type === 'tool' && updated[i].status !== 'done') {
        target = i
        break
      }
    }
  }

  if (target !== -1) {
    const tool = updated[target]
    const skills = Array.isArray(tool.skills) ? tool.skills : []
    updated[target] = {
      ...tool,
      skills: skills.includes(skill) ? skills : [...skills, skill],
      ...(tool.tool === 'Skill' ? { skill } : {}),
      ...(event?.tool_use_id && !tool.tool_use_id
        ? { tool_use_id: event.tool_use_id }
        : {}),
    }
    return updated
  }

  const latestTool = [...updated].reverse().find(item => item?.type === 'tool')
  if (Array.isArray(latestTool?.skills) && latestTool.skills.includes(skill)) {
    return prev
  }

  return [...updated, {
    type: 'tool',
    tool: 'Skill',
    skill,
    skills: [skill],
    input: '',
    output: '',
    status: 'done',
  }]
}

/**
 * Append a streamed text delta to its provider message item.
 *
 * A synchronous question can be published between two deltas belonging to
 * the SAME Codex assistant-message item. Matching only the trailing block
 * puts the later delta after the question and disables the still-live card.
 * `text_item_id` restores the provider's ownership across that interleave.
 */
export function appendTextItem(prev, content, {
  textItemId = null,
  forceNew = false,
} = {}) {
  const updated = [...prev]
  if (textItemId) {
    for (let i = updated.length - 1; i >= 0; i -= 1) {
      const item = updated[i]
      if (item?.type === 'text' && item.text_item_id === textItemId) {
        updated[i] = { ...item, content: (item.content || '') + content }
        return updated
      }
    }
  }
  const last = updated[updated.length - 1]
  const sameLegacyItem = !textItemId || !last?.text_item_id
  if (last?.type === 'text' && !forceNew && sameLegacyItem) {
    updated[updated.length - 1] = {
      ...last,
      content: (last.content || '') + content,
      ...(textItemId ? { text_item_id: textItemId } : {}),
    }
  } else {
    updated.push({
      type: 'text',
      content,
      ...(textItemId ? { text_item_id: textItemId } : {}),
    })
  }
  return updated
}

/** Remove one provider-owned text item that was abandoned before completion. */
export function discardTextItem(prev, textItemId) {
  if (!textItemId) return prev
  for (let i = prev.length - 1; i >= 0; i -= 1) {
    const item = prev[i]
    if (item?.type === 'text' && item.text_item_id === textItemId) {
      const updated = [...prev]
      updated.splice(i, 1)
      return updated
    }
  }
  return prev
}

/** Replace the authoritative full text for one provider message item. */
export function replaceTextItem(prev, content, {
  textItemId = null,
  forceNew = false,
} = {}) {
  const updated = [...prev]
  // A text_boundary with no intervening deltas means the completion is the
  // first visible payload for a NEW assistant-message item. Preserve that
  // boundary instead of replacing the prior item's text.
  if (forceNew) {
    updated.push({
      type: 'text',
      content,
      ...(textItemId ? { text_item_id: textItemId } : {}),
    })
    return updated
  }
  if (textItemId) {
    for (let i = updated.length - 1; i >= 0; i -= 1) {
      const item = updated[i]
      if (item?.type === 'text' && item.text_item_id === textItemId) {
        updated[i] = { ...item, content }
        return updated
      }
    }
  }

  const trailingIdx = updated.length - 1
  const trailing = updated[trailingIdx]
  // Legacy catch-up logs have no text_item_id. Repair the observed
  // prefix -> question -> suffix -> full-text sequence deterministically.
  if (trailing?.type === 'text') {
    let sawQuestion = false
    for (let i = trailingIdx - 1; i >= 0; i -= 1) {
      const item = updated[i]
      if (item?.type === 'question') {
        sawQuestion = true
        continue
      }
      if (item?.type !== 'text' || !sawQuestion) continue
      const prefix = item.content || ''
      const suffix = trailing.content || ''
      if (prefix && content.startsWith(prefix)
          && (content === prefix + suffix || content.endsWith(suffix))) {
        updated[i] = { ...item, content }
        updated.splice(trailingIdx, 1)
        return updated
      }
      break
    }
    // A final-only envelope may have no preceding delta or boundary. Distinct
    // known identities are separate items; retain the legacy trailing repair
    // only when one side lacks identity, adopting the final's id if available.
    if (!(textItemId && trailing.text_item_id && trailing.text_item_id !== textItemId)) {
      updated[trailingIdx] = {
        ...trailing,
        content,
        ...(textItemId ? { text_item_id: textItemId } : {}),
      }
      return updated
    }
  }
  // Provider item ids are best-effort. Codex request_user_input has been
  // observed to interrupt after a prefix and then complete that SAME message
  // item with a different id: prefix -> unanswered question -> full text.
  // Nothing genuinely new can follow an unanswered protocol barrier, so put
  // the authoritative completion back into the preceding text item. Appending
  // it would duplicate the reply and disable the still-live question card.
  if (trailing?.type === 'question' && !trailing.answers) {
    for (let i = trailingIdx - 1; i >= 0; i -= 1) {
      const item = updated[i]
      if (item?.type !== 'text') continue
      const prefix = item.content || ''
      if (prefix && content.startsWith(prefix)) {
        updated[i] = { ...item, content }
        return updated
      }
      break
    }
  }
  updated.push({
    type: 'text',
    content,
    ...(textItemId ? { text_item_id: textItemId } : {}),
  })
  return updated
}

/**
 * Repair already-persisted copies of the same provider ordering defect.
 *
 * Old rows have no text_item_id (transport identity is intentionally stripped
 * before persistence), but the malformed shape is still unambiguous: a partial
 * text prefix, an UNANSWERED question barrier, then a full text block beginning
 * with that prefix. Return the original array when no repair is needed so
 * React memoization remains effective for every normal message.
 */
export function repairInterleavedQuestionText(blocks) {
  if (!Array.isArray(blocks) || blocks.length < 3) return blocks
  let repaired = null
  for (let i = 1; i < blocks.length - 1; i += 1) {
    const source = repaired || blocks
    const question = source[i]
    const prefixBlock = source[i - 1]
    const fullBlock = source[i + 1]
    if (question?.type !== 'question' || question.answers) continue
    if (prefixBlock?.type !== 'text' || fullBlock?.type !== 'text') continue
    const prefix = prefixBlock.content || ''
    const full = fullBlock.content || ''
    if (!prefix || !full.startsWith(prefix)) continue
    if (!repaired) repaired = [...blocks]
    repaired[i - 1] = { ...prefixBlock, content: full }
    repaired.splice(i + 1, 1)
    i -= 1
  }
  return repaired || blocks
}

export function isQuestionTool(tool) {
  return QUESTION_TOOLS.has(tool)
}

export function isRestartRequestTool(tool) {
  if (typeof tool !== 'string') return false
  return tool === 'mobius_control:request_restart'
    || tool === 'mcp__mobius_control__request_restart'
}

export function legacyRestartActivityOwners(blocks, projectionVersion) {
  const owners = new Set()
  if (
    !Array.isArray(blocks)
    || (Number.isInteger(projectionVersion) && projectionVersion >= 1)
  ) return owners

  let latestCandidate = null
  blocks.forEach(block => {
    if (
      block?.type === 'tool'
      && isRestartRequestTool(block.tool)
      && !toolBlockFailed(block)
    ) {
      latestCandidate = block
      return
    }
    if (
      block?.type === 'activity'
      && Array.isArray(block.entries)
      && block.entries.some(({ item }) => (
        item?.type === 'tool' && isRestartRequestTool(item.tool)
      ))
    ) {
      latestCandidate = block
      return
    }
    if (
      block?.type !== 'question'
      || block?.platform_action?.type !== 'restart'
    ) return
    if (latestCandidate?.type === 'activity') owners.add(latestCandidate)
    latestCandidate = null
  })
  return owners
}

export function restartCardActivityEntries(entries, ownsRestartCard) {
  if (!ownsRestartCard || !Array.isArray(entries)) return entries
  let twinIndex = -1
  entries.forEach(({ item }, index) => {
    if (
      item?.type === 'tool'
      && isRestartRequestTool(item.tool)
      && !toolBlockFailed(item)
    ) twinIndex = index
  })
  return twinIndex < 0
    ? entries
    : entries.filter((_, index) => index !== twinIndex)
}

/**
 * Indices of redundant AskUserQuestion tool blocks in a PERSISTED
 * message's `blocks` array — the raw tool twin of a question card that
 * should not render alongside the card.
 *
 * The live stream absorbs the tool twin: upsertQuestionItem REPLACES the
 * running AskUserQuestion tool item with the question card in place. The
 * backend persistence path (events.process_event) does NOT — `tool_start`
 * appends a `tool` block and the later `question` event appends a separate
 * `question` block, so a reopened chat shows a collapsed "AskUserQuestion"
 * tool row above the answered card. This computes which tool blocks to skip
 * at render time so the persisted view matches the live view, with no
 * backend migration (it fixes already-persisted old chats too).
 *
 * Pair each card with the latest matching tool before it. Earlier failed
 * attempts stay visible, while the successful call represented by the card
 * is pure noise. The one-pass pairing mirrors the backend projection.
 *
 * @param {Array<object>} blocks  a persisted message's blocks
 * @returns {Set<number>} indices into `blocks` to skip when rendering
 */
export function suppressedQuestionToolIndices(blocks) {
  const suppressed = new Set()
  if (!Array.isArray(blocks)) return suppressed
  const questionIds = new Set(blocks
    .filter(b => b?.type === 'question' && typeof b.question_id === 'string')
    .map(b => b.question_id))
  const latestUnowned = { question: null, restart: null }
  blocks.forEach((b, i) => {
    if (b?.type === 'tool') {
      if (questionIds.has(b.owner_card_question_id)) suppressed.add(i)
      const family = isQuestionTool(b.tool)
        ? 'question'
        : isRestartRequestTool(b.tool) ? 'restart' : null
      if (family === null || toolBlockFailed(b)) return
      latestUnowned[family] = i
      return
    }
    if (b?.type !== 'question') return
    const family = b?.platform_action?.type === 'restart' ? 'restart' : 'question'
    const twin = latestUnowned[family]
    if (twin !== null) {
      suppressed.add(twin)
      latestUnowned[family] = null
    }
  })
  return suppressed
}

// One stable text block per card, so memoized Markdown and cached image
// lookups see the same object across renders.
const cardMessageBlocks = new WeakMap()

/**
 * The closing message a saved owner card carries, as the ordinary assistant
 * text block it renders as, directly above its card. Null when it has none
 * (every card saved before the field existed).
 */
export function cardMessageBlock(block) {
  if (block?.type !== 'question') return null
  if (typeof block.message !== 'string' || !block.message.trim()) return null
  let text = cardMessageBlocks.get(block)
  if (!text) {
    text = { type: 'text', content: block.message, ownerCard: block }
    cardMessageBlocks.set(block, text)
  }
  return text
}

/**
 * The blocks MsgContent renders in place, each with its rendered position
 * `idx` — the number its text carries as `data-markdown-block`. Deliverables
 * (`generated_files`) are positioned separately, so they do not change the
 * visible tail used by Resume/Try-now ownership, and the persisted transcript
 * keeps the raw AskUserQuestion tool block AND its question card (backend
 * events.process_event appends both) while the live stream absorbs that twin
 * into the card; skipping it here makes a reopened chat match the live view
 * and cleans up already-persisted chats with no backend migration. Anything
 * that locates a rendered block (a reply's Copy) must number blocks this way.
 */
export function renderedBlockEntries(blocks) {
  const skipToolIdx = suppressedQuestionToolIndices(blocks)
  return blocks
    .flatMap((item, rawIdx) => {
      if (item?.type === 'generated_files' || skipToolIdx.has(rawIdx)) return []
      const message = cardMessageBlock(item)
      return message ? [message, item] : [item]
    })
    .map((item, idx) => ({ item, idx }))
}

/**
 * Applies a `question` event to the stream items.
 *
 * Merge policy, in priority order:
 *  1. A question item with the same questionKey exists → update it
 *     in place. The incoming event's `questions` win (partial
 *     deliveries grow the list), but answers already on the item
 *     (patchQuestionAnswers' optimistic update) are kept when the
 *     incoming event carries none — question events never carry
 *     answers, and wiping them flipped an answered card back to
 *     pending. Mirrors the answer-carry in ChatView's bridge
 *     promote and chat_writer's writeback merge.
 *  2. A RUNNING question-tool item exists → the card replaces it at
 *     that index (`absorbedTool` remembers the open tool lifecycle
 *     so the post-answer tool_output/tool_end resolve to this item
 *     instead of corrupting an unrelated tool block).
 *  3. Otherwise append (Codex publishes no tool_start for
 *     request_user_input today, so its cards take this path).
 *
 * @param {Array<object>} prev  current stream items
 * @param {object} incoming  `{type:'question', questions, question_id?}`
 * @returns {Array<object>} next stream items (new array when changed)
 */
export function upsertQuestionItem(prev, incoming) {
  const key = questionKey(incoming)
  const idx = prev.findIndex(
    it => it.type === 'question' && questionKey(it) === key
  )
  if (idx !== -1) {
    const existing = prev[idx]
    const merged = { ...incoming }
    if (existing.secure_input) {
      merged.secure_input = { ...incoming.secure_input, ...existing.secure_input }
    }
    if (existing.response_mode) merged.response_mode = existing.response_mode
    if (existing.platform_action && !merged.platform_action) {
      merged.platform_action = existing.platform_action
    }
    if (existing.key_request && !merged.key_request) merged.key_request = existing.key_request
    if (existing.message && !merged.message) merged.message = existing.message
    if (existing.answers && !merged.answers) merged.answers = existing.answers
    if (existing.absorbedTool) merged.absorbedTool = existing.absorbedTool
    if (existing.absorbedToolUseId) {
      merged.absorbedToolUseId = existing.absorbedToolUseId
    }
    const updated = [...prev]
    updated[idx] = merged
    return updated
  }
  for (let i = prev.length - 1; i >= 0; i--) {
    const it = prev[i]
    if (it.type === 'tool' && it.status === 'running' && isQuestionTool(it.tool)) {
      const updated = [...prev]
      updated[i] = {
        ...incoming,
        absorbedTool: it.tool,
        ...(it.tool_use_id ? { absorbedToolUseId: it.tool_use_id } : {}),
      }
      return updated
    }
  }
  return [...prev, incoming]
}

/**
 * Index of an open tool lifecycle. Stable identity is authoritative when the
 * event carries it; positional matching remains only for legacy id-less wire
 * events. A lone id-less block can safely adopt a late id, but a batch is never
 * guessed at.
 */
function openToolLifecycleIndex(items, toolUseId = null) {
  if (toolUseId) {
    for (let i = items.length - 1; i >= 0; i--) {
      const it = items[i]
      if (it.type === 'tool' && it.tool_use_id === toolUseId) return i
      if (it.type === 'question' && it.absorbedTool
          && it.absorbedToolUseId === toolUseId) return i
    }
    let candidate = -1
    for (let i = 0; i < items.length; i++) {
      const it = items[i]
      if (it.type === 'tool' && it.status === 'running' && !it.tool_use_id) {
        if (candidate !== -1) return -1
        candidate = i
      } else if (it.type === 'question' && it.absorbedTool
          && !it.absorbedToolUseId) {
        if (candidate !== -1) return -1
        candidate = i
      }
    }
    return candidate
  }
  for (let i = items.length - 1; i >= 0; i--) {
    const it = items[i]
    if (it.type === 'tool' && it.status === 'running') return i
    if (it.type === 'question' && it.absorbedTool) return i
  }
  return -1
}

// Matches backend events.TOOL_OUTPUT_INLINE_THRESHOLD: the live tail kept for
// a running command's appended output pieces.
const LIVE_TOOL_OUTPUT_TAIL = 4096

/**
 * Applies a `tool_output` event. A piece marked `output_delta` (Codex
 * command output, streamed as new chunks rather than the text so far)
 * is appended, keeping a bounded tail. Every other output — including
 * the completed event's full aggregate — replaces, exactly as
 * backend events.process_event does. Output aimed at an absorbed
 * question is swallowed: the answered card already shows the same
 * content as the "Your questions have been answered" echo.
 */
export function attachToolOutput(prev, content, event = null) {
  const i = openToolLifecycleIndex(prev, event?.tool_use_id)
  if (i === -1 || prev[i].type === 'question') return prev
  const updated = [...prev]
  const output = event?.output_delta === true
    ? `${updated[i].output || ''}${content || ''}`.slice(-LIVE_TOOL_OUTPUT_TAIL)
    : content
  const block = { ...updated[i], output }
  // The backend reduces large output before it reaches either SSE or
  // persistence. Preserve the reduction metadata on the live item too, so an
  // expanded tool can fetch its stashed full text immediately instead of
  // treating the excerpt as complete until the turn settles and reloads.
  if (event?.tool_use_id && !block.tool_use_id) {
    block.tool_use_id = event.tool_use_id
  }
  // Settle a Memory lookup from "searching" to the notes it actually returned.
  // The backend stamps this from the bounded structured tail that survives any
  // large-output carving.
  if (event?.recall) {
    block.recall = event.recall
  }
  if (event?.app_activity) {
    block.app_activity = event.app_activity
  }
  // Peer-network results follow the same two-phase contract: a provider-
  // neutral running marker arrives on start/input, then the sink stamps the
  // bounded authoritative receipt onto the completed output.
  if (event?.peer_message) {
    block.peer_message = event.peer_message
  }
  if (typeof event?.owner_card_question_id === 'string') {
    block.owner_card_question_id = event.owner_card_question_id
  }
  // A screenshot step names the chat-media picture it saved, so opening it
  // live never downloads the full stored result.
  if (typeof event?.saved_image === 'string') {
    block.saved_image = event.saved_image
  }
  if (event?.output_exit_code != null) {
    block.output_exit_code = event.output_exit_code
  }
  if (event?.output_truncated) {
    block.output_truncated = true
    block.output_full_len = event.output_full_len
  }
  updated[i] = block
  return updated
}

/**
 * Applies a `generated_file` event to one provider-neutral turn block.
 * Deliverables render after the answer and are never tied to a guessed tool.
 * A native picture is the exception the server states outright: it carries
 * the step that produced it and its decoded size (events.py keeps the same
 * fields), so it shows beside that step in a frame sized before it loads.
 */
export function attachGeneratedFile(prev, event) {
  const name = event?.name
  if (!name) return prev
  const entry = {
    name,
    size: event.size,
    mime_type: event.mime_type,
    previewable: event.previewable === true,
  }
  if (typeof event.sha256 === 'string') entry.sha256 = event.sha256
  if (typeof event.source_tool_use_id === 'string' && event.source_tool_use_id) {
    entry.source_tool_use_id = event.source_tool_use_id
  }
  if ([event.width, event.height].every(side => Number.isInteger(side) && side > 0)) {
    entry.width = event.width
    entry.height = event.height
  }
  const i = prev.findLastIndex(it => it.type === 'generated_files')
  if (i < 0) return [...prev, { type: 'generated_files', files: [entry] }]
  const block = prev[i]
  const existing = Array.isArray(block.files) ? block.files : []
  if (existing.some(f => f.name === name)) return prev  // idempotent
  const updated = [...prev]
  updated[i] = { ...block, files: [...existing, entry] }
  return updated
}

/**
 * Applies a `viewed_image` event: the chat snapshot of exactly the image a
 * finished ViewImage sent to the model. Codex records that image only after
 * the view completes, so the runner binds it when the turn ends. Exact id
 * only, so a snapshot can never land on a different view; idempotent under
 * catch-up replay.
 */
export function attachViewedImage(prev, event) {
  const name = event?.viewed_image_media
  const toolUseId = event?.tool_use_id
  if (!toolUseId || typeof name !== 'string' || !VIEWED_SNAPSHOT_NAME.test(name)) return prev
  const i = prev.findLastIndex(
    it => it.type === 'tool' && it.tool === 'ViewImage' && it.tool_use_id === toolUseId,
  )
  if (i < 0 || prev[i].viewed_image_media === name) return prev
  const updated = [...prev]
  updated[i] = { ...prev[i], viewed_image_media: name }
  return updated
}

/**
 * Applies a `tool_sources` event to the search block that produced it.
 * Sources are small metadata, so they stay inline on the tool item.
 *
 * Matching is by `tool_use_id`: a turn can run several WebSearch calls in ONE
 * batch, and their results then arrive back to back while the LAST search item
 * is the trailing one — so matching by position alone lands every batch
 * member on that one item, each overwriting the previous, and only the final
 * search's sources survive. Events with no id (a provider that does not stamp
 * one) keep the historical last-WebSearch fallback rather than dropping.
 */
export function attachToolSources(prev, sources, toolUseId) {
  if (!Array.isArray(sources) || sources.length === 0) return prev
  let idx = -1
  if (toolUseId) {
    idx = prev.findLastIndex(
      it => it.type === 'tool'
        && it.tool === 'WebSearch'
        && it.tool_use_id === toolUseId,
    )
    // An explicit id is authoritative: never misattribute its sources to a
    // different search merely because that search is the trailing one.
    if (idx < 0) return prev
  } else {
    idx = prev.findLastIndex(it => it.type === 'tool' && it.tool === 'WebSearch')
  }
  if (idx < 0) return prev
  const updated = [...prev]
  // Merge rather than replace: keeps a block correct when one search reports
  // across several events, and stays idempotent under the catch-up burst,
  // which replays every event from the start of the turn.
  const merged = []
  const indexByUrl = new Map()
  const addSources = collection => {
    const limit = Math.min(collection.length, MAX_MESSAGE_SOURCES)
    for (let i = 0; i < limit; i++) {
      const source = boundedMessageSource(collection[i])
      if (!source) continue
      const existingIndex = indexByUrl.get(source.url)
      if (existingIndex != null) {
        merged[existingIndex] = enrichMessageSource(merged[existingIndex], source)
        continue
      }
      if (merged.length >= MAX_MESSAGE_SOURCES) continue
      indexByUrl.set(source.url, merged.length)
      merged.push(source)
    }
  }
  addSources(updated[idx].sources || [])
  addSources(sources)
  updated[idx] = { ...updated[idx], sources: merged }
  return updated
}

/**
 * Applies a `thinking` event (the agent's extended reasoning). Like
 * text, consecutive thinking deltas coalesce into a single trailing
 * `{type:'thinking'}` item; a thinking that arrives after any other
 * item (text, a tool block) opens a fresh thinking item so the
 * reasoning stays in emit-order. Empty content is a no-op. The caller
 * is responsible for flushing any pending typewriter text first.
 */
export function appendThinkingChunk(
  prev,
  chunk,
  at = Date.now(),
  ts = null,
  segmentId = null,
  metadata = null,
) {
  const deferred = !!metadata?.thinking_deferred
  if (!chunk && !deferred) return prev
  const last = prev[prev.length - 1]
  const eventTs = Number.isFinite(ts) ? ts : null
  const thinkingId = metadata?.thinking_id || null
  if (last && last.type === 'thinking'
      && (!thinkingId || !last.thinking_id || thinkingId === last.thinking_id)) {
    const startedAt = Number.isFinite(last.startedAt) ? last.startedAt : at
    const firstTs = Number.isFinite(last.firstTs) ? last.firstTs : eventTs
    const updated = [...prev]
    const segmentChanged = segmentId != null
      && last.segmentId != null
      && segmentId !== last.segmentId
    updated[updated.length - 1] = {
      ...last,
      startedAt,
      firstTs,
      // Client wall-clock of THIS (latest) delta. Paired with duration_ms (the
      // runner-measured span up to here), this lets the live ticker survive a
      // reconnect/catch-up replay — see thinkingElapsedMs.
      lastAt: at,
      // Token deltas inside one provider segment concatenate verbatim. A new
      // summary/content index is a semantic paragraph, not another token.
      // Legacy events have no identity and keep the old raw-concat behavior.
      content: deferred
        ? ''
        : (last.content || '') + (segmentChanged ? '\n\n' : '') + chunk,
      ...(thinkingId ? { thinking_id: thinkingId } : {}),
      ...(deferred ? {
        thinking_deferred: true,
        thinking_revision: metadata.thinking_revision,
      } : {}),
      ...(segmentId != null ? { segmentId } : {}),
      duration_ms: Number.isFinite(firstTs) && Number.isFinite(eventTs)
        ? Math.max(0, eventTs - firstTs)
        : Math.max(0, at - startedAt),
    }
    return updated
  }
  return [...prev, {
    type: 'thinking',
    content: deferred ? '' : chunk,
    startedAt: at,
    firstTs: eventTs,
    lastAt: at,
    duration_ms: 0,
    ...(thinkingId ? { thinking_id: thinkingId } : {}),
    ...(deferred ? {
      thinking_deferred: true,
      thinking_revision: metadata.thinking_revision,
    } : {}),
    ...(segmentId != null ? { segmentId } : {}),
  }]
}

/** Apply a provider's completed thinking block. The backend treats the
 * completed block as the record and sends `thinking_final` only when it
 * changed the thought (a streamed chunk was lost), carrying the repaired whole
 * thought and its `thinking_id`. Replace that thought in place; if it never
 * streamed here, it is new content. Deferred (lazily fetched) thoughts are
 * refreshed from the server by revision, so they are left alone. */
export function replaceThinkingContent(prev, thinkingId, content) {
  if (!thinkingId || !content) return prev
  for (let i = prev.length - 1; i >= 0; i -= 1) {
    const item = prev[i]
    if (item?.type !== 'thinking' || item.thinking_id !== thinkingId) continue
    if (item.thinking_deferred || item.content === content) return prev
    const updated = [...prev]
    updated[i] = { ...item, content }
    return updated
  }
  return appendThinkingChunk(prev, content, Date.now(), null, null, {
    thinking_id: thinkingId,
  })
}

/** Render-time repair for already-persisted reasoning from clients that lost
 * provider segment identity. Adjacent bold summary headings were stored as
 * `****`; restore only that unambiguous Markdown seam. New events carry
 * segment_id and are separated before persistence, so this is legacy-only. */
export function thinkingContentForDisplay(content) {
  return String(content || '').replaceAll('****', '**\n\n**')
}

/**
 * Wall-clock elapsed (ms) to show on a LIVE thinking block, anchored to the
 * runner's clock so it survives a reconnect/catch-up replay.
 *
 * The naive `now - startedAt` breaks on reconnect: the server replays the whole
 * in-flight turn as a burst, so every thinking delta is re-processed "now" and
 * `startedAt` collapses to the reconnect instant — the timer restarts at 1s no
 * matter how long the runner has actually been thinking.
 *
 * Instead: `duration_ms` is the runner-measured span up to the most recent
 * delta (eventTs − firstTs, from timestamps the replayed events still carry),
 * and `lastAt` is the client time that delta was received. Elapsed is that span
 * plus the wall-clock tail since — replay-invariant, because a burst leaves
 * duration_ms at the true full span and lastAt at the reconnect moment.
 *
 * Falls back to `now - startedAt` for legacy items with no `lastAt` (and for a
 * provider that sends no runner timestamps, where duration_ms is itself
 * client-measured and paired with lastAt=at, the two forms coincide).
 */
export function thinkingElapsedMs(item, now) {
  if (item && Number.isFinite(item.lastAt)) {
    const base = Number.isFinite(item.duration_ms) ? item.duration_ms : 0
    return base + Math.max(0, now - item.lastAt)
  }
  const startedAt = item && Number.isFinite(item.startedAt) ? item.startedAt : now
  return Math.max(0, now - startedAt)
}

/**
 * Re-anchor the trailing live thinking block when a catch-up replay finishes.
 *
 * Replayed deltas arrive in a burst, so their client `lastAt` values describe
 * replay time rather than the time the runner originally emitted them. The
 * catch_up_done marker carries the server clock at the end of that replay;
 * comparing it with the block's server-authored `firstTs` restores the quiet
 * interval since the most recent reasoning delta. Without this step a block
 * containing one summary event restarts at "1 second" whenever the chat
 * remounts, even though the turn has been thinking for minutes.
 */
export function anchorReplayedThinking(items, replayTs, at = Date.now()) {
  if (!Array.isArray(items) || items.length === 0) return items
  if (!Number.isFinite(replayTs) || !Number.isFinite(at)) return items
  const i = items.length - 1
  const item = items[i]
  if (item?.type !== 'thinking' || !Number.isFinite(item.firstTs)) return items

  const replayElapsed = Math.max(0, replayTs - item.firstTs)
  const currentDuration = Number.isFinite(item.duration_ms) ? item.duration_ms : 0
  const duration_ms = Math.max(currentDuration, replayElapsed)
  const updated = [...items]
  updated[i] = { ...item, duration_ms, lastAt: at }
  return updated
}

/**
 * Applies a `tool_end` event. A running tool flips to done; an
 * absorbed question's lifecycle closes by dropping `absorbedTool`
 * (the card itself has no status), so a later tool_output can never
 * resolve to it.
 */
export function closeToolLifecycle(prev, toolUseId = null) {
  const i = openToolLifecycleIndex(prev, toolUseId)
  if (i === -1) return prev
  const updated = [...prev]
  if (updated[i].type === 'question') {
    const {
      absorbedTool: _absorbed,
      absorbedToolUseId: _absorbedId,
      ...rest
    } = updated[i]
    updated[i] = rest
  } else {
    updated[i] = { ...updated[i], status: 'done' }
  }
  return updated
}

/**
 * Terminal sweep for an `error` event: every open lifecycle closes —
 * running tools flip to done, absorbed questions drop their flag (no
 * tool_end is coming after a provider error).
 */
export function closeAllToolLifecycles(prev) {
  return prev.map(b => {
    if (b.type === 'tool' && b.status === 'running') {
      return { ...b, status: 'done' }
    }
    if (b.type === 'question' && b.absorbedTool) {
      const {
        absorbedTool: _absorbed,
        absorbedToolUseId: _absorbedId,
        ...rest
      } = b
      return rest
    }
    return b
  })
}

/** The compaction marker, in the block shape the server saves (events.py): its
 *  start appends it running, its end settles that one or, when only the end
 *  was reported, appends it settled. */
export function applyCompactionEvent(prev, event) {
  if (event.type === 'context_compacted') {
    const index = prev.findLastIndex(item => item.type === 'context_compaction')
    if (prev[index]?.status === 'running') {
      const { status: _status, ...settled } = prev[index]
      return prev.map((item, at) => (at === index ? settled : item))
    }
  }
  return [...prev, {
    type: 'context_compaction',
    ...(event.type === 'context_compacting' ? { status: 'running' } : {}),
    ...(event.provider ? { provider: event.provider } : {}),
    ...(event.trigger ? { trigger: event.trigger } : {}),
  }]
}

/** One marker for a run of steps only the chat's owner is sent. It arrives
 *  again for the same run once that is more than `minor`. */
export function applyWorkEvent(prev, event) {
  const last = prev.at(-1)
  // A minor step never makes the run it belongs to minor again.
  if (last?.type === 'work' && (event.minor || !last.minor)) return prev
  const before = last?.type === 'work' ? prev.slice(0, -1) : prev
  return [...before, { type: 'work', ...(event.minor ? { minor: true } : {}) }]
}

/**
 * Apply a terminal error using the same ordering contract as the durable
 * transcript reducer. A planned restart can arrive after an unanswered
 * question was already rendered; the question remains the tail interaction,
 * so its pause marker belongs immediately before it. Other errors keep the
 * existing latest-error-wins behavior.
 */
export function upsertTerminalErrorItem(prev, event = {}) {
  const updated = closeAllToolLifecycles(prev)
  const incoming = {
    type: 'error',
    message: event.message || '',
    ...(event.resumable ? { resumable: true } : {}),
    ...(event.pause ? { pause: event.pause } : {}),
  }
  const restartPause = incoming.pause?.kind === 'restart'
  let trailingOpenStart = updated.length
  if (restartPause) {
    while (trailingOpenStart > 0) {
      const block = updated[trailingOpenStart - 1]
      if (block?.type !== 'question' || block.answers) break
      trailingOpenStart -= 1
    }
  }

  if (restartPause && trailingOpenStart < updated.length) {
    // The answer is the continuation. A competing Resume control on the
    // adjacent pause marker would offer the wrong action.
    delete incoming.resumable
    const previousIndex = trailingOpenStart - 1
    if (
      previousIndex >= 0
      && updated[previousIndex]?.type === 'error'
      && updated[previousIndex]?.pause?.kind === 'restart'
    ) {
      updated[previousIndex] = incoming
    } else {
      updated.splice(trailingOpenStart, 0, incoming)
    }
    return updated
  }

  if (updated.at(-1)?.type === 'error') {
    updated[updated.length - 1] = incoming
  } else {
    updated.push(incoming)
  }
  return updated
}

// ---------------------------------------------------------------------------
// Live subagent helpers — task_start / task_progress / task_done ENRICH the
// existing Task/Agent tool block; they are metadata about a tool call that
// already exists and owns its own output/expand/lifecycle. This mirrors the
// skill_loaded enrichment (a `skill` field stamped onto the Skill tool block),
// NOT the question card (which is a second wire shape of one UI object). There
// is no standalone subagent stream item and no tool-twin suppression: the Task
// ToolBlock stays intact and its helper metadata rides catch-up reconcile (tool
// blocks reconcile by tool_use_id) and promotion (streamItemToBlock spreads all
// tool fields) for free. Backend card 247 persists the identical shape, so the
// live, promoted, and reloaded views are the same rendering.
//
// Shape stamped onto the block:
//   tool.subagent = { "<task_id>": {description, task_type, status,
//                                   last_tool_name, usage, summary,
//                                   startedAt, lastAt} }
// status ∈ 'running' | 'done' | 'failed' | 'killed' | 'stopped'.

// A helper is terminal once it reaches any of these; a late or replayed
// task_start / task_progress must never move it back to 'running'.
const TERMINAL_TASK_STATUSES = new Set(['done', 'failed', 'killed', 'stopped'])

// task_done carries status ∈ done/completed/failed/killed/stopped. Normalize the
// SDK's 'completed' to 'done'; every other terminal value renders as-is. An
// unrecognised terminal reads as a plain completion.
function normalizeTaskStatus(status) {
  if (status === 'completed') return 'done'
  if (TERMINAL_TASK_STATUSES.has(status)) return status
  return 'done'
}

function helperShallowEqual(a, b) {
  if (a === b) return true
  if (!a || !b) return false
  const ka = Object.keys(a)
  const kb = Object.keys(b)
  if (ka.length !== kb.length) return false
  for (const k of ka) {
    if (a[k] !== b[k]) return false
  }
  return true
}

// Merge one task_* event into a helper record, returning the SAME reference when
// nothing changed (the idempotent-replay no-op). Enforces the invariants: a
// terminal helper never downgrades to running; description/summary already
// present are never wiped by a later event that carries null.
function mergeSubagentHelper(existing, event, now) {
  const base = existing || {}
  const wasTerminal = !!existing && TERMINAL_TASK_STATUSES.has(existing.status)
  let next
  if (event.type === 'task_start') {
    next = {
      ...base,
      description: event.description || base.description || '',
      task_type: event.task_type || base.task_type || '',
      // A re-delivered start on an already-finished helper keeps the terminal
      // status; a genuine first start opens it as running.
      status: wasTerminal ? existing.status : 'running',
      startedAt: Number.isFinite(base.startedAt) ? base.startedAt : now,
    }
  } else if (event.type === 'task_progress') {
    // A tick only annotates a live helper; one replayed after task_done must not
    // revive the timer or reopen the terminal state.
    if (wasTerminal) return existing
    next = {
      ...base,
      status: base.status || 'running',
      last_tool_name: event.last_tool_name != null
        ? event.last_tool_name : (base.last_tool_name ?? null),
      usage: event.usage != null ? event.usage : (base.usage ?? null),
      startedAt: Number.isFinite(base.startedAt) ? base.startedAt : now,
      lastAt: now,
    }
  } else if (event.type === 'task_done') {
    const nextStatus = normalizeTaskStatus(event.status)
    const nextSummary = event.summary != null ? event.summary : (base.summary ?? null)
    // A redundant terminal done — same status and summary, re-delivered at a
    // fresh wall-clock (both terminal SDK surfaces firing, or a catch-up replay)
    // — must return the SAME reference. Rewriting lastAt to a new now would mint
    // a new helper/tool/items array on every replay and defeat the tool block's
    // identity-preserving reconciliation.
    if (wasTerminal
        && existing.status === nextStatus
        && (existing.summary ?? null) === nextSummary) {
      return existing
    }
    next = {
      ...base,
      status: nextStatus,
      summary: nextSummary,
      startedAt: Number.isFinite(base.startedAt) ? base.startedAt : now,
      lastAt: now,
    }
  } else {
    return existing
  }
  return helperShallowEqual(base, next) ? existing : next
}

/**
 * Applies a task_start / task_progress / task_done event by ENRICHING the
 * matching Task/Agent tool block's `subagent` map. One reducer for all three
 * (mirrors the skill_loaded stamp). Pure and idempotent — replaying a whole
 * lifecycle burst leaves exactly one helper on the block.
 *
 * Target resolution, in order:
 *   1. by task_id — the tool block already carrying this helper. MANDATORY
 *      first: Claude's terminal TaskUpdatedMessage emits tool_use_id:null
 *      (claude_sdk_runner.py), so a task_done may have no tool_use_id and can
 *      only be routed through the helper it already created.
 *   2. by tool_use_id — the tool block that started it. This is how a
 *      task_start finds its block, and how a task_done materializes a helper
 *      whose task_start was missed.
 * No host tool block for either key → a no-op (nothing to annotate).
 *
 * @param {Array<object>} items  current stream items
 * @param {object} event  a task_start/task_progress/task_done event
 * @param {number} now  client clock, stamped onto startedAt/lastAt
 * @returns {Array<object>} next items (new array when changed, else `items`)
 */
export function applyTaskEvent(items, event, now = Date.now()) {
  if (!event || event.task_id == null) return items
  const taskId = event.task_id
  const toolUseId = event.tool_use_id ?? null

  let idx = items.findIndex(
    it => it.type === 'tool'
      && it.subagent
      && Object.prototype.hasOwnProperty.call(it.subagent, taskId)
  )
  if (idx === -1 && toolUseId != null) {
    // Any tool that started the task hosts it, exactly as the backend persists
    // it: an agent helper on Task/Agent, a shell task on its Bash call (which is
    // how a live command row learns it went to the background — toolTasks.js).
    idx = items.findIndex(
      it => it.type === 'tool' && it.tool_use_id === toolUseId
    )
  }

  // A Memory lookup run as a background Bash task settles on its task_done:
  // the backend stamps the recall on that event. The host is the Bash block
  // that deferred, found by task_id (backend-persisted helper) or tool_use_id.
  const recall = event.type === 'task_done' && event.recall
    && typeof event.recall === 'object' ? event.recall : null
  if (recall) {
    const recallIdx = idx !== -1 ? idx : items.findIndex(
      it => it.type === 'tool'
        && it.recall && it.recall.task_id === taskId
        && (toolUseId == null || it.tool_use_id === toolUseId)
    )
    if (recallIdx !== -1 && items[recallIdx].recall !== recall) {
      const updated = [...items]
      updated[recallIdx] = { ...items[recallIdx], recall }
      if (idx === -1) return updated
      items = updated
    }
  }
  const appActivity = event.type === 'task_done' && event.app_activity
    && typeof event.app_activity === 'object' ? event.app_activity : null
  if (appActivity) {
    const activityIdx = idx !== -1 ? idx : items.findIndex(
      it => it.type === 'tool'
        && it.app_activity?.task_id === taskId
        && (toolUseId == null || it.tool_use_id === toolUseId)
    )
    if (activityIdx !== -1 && items[activityIdx].app_activity !== appActivity) {
      const updated = [...items]
      updated[activityIdx] = {
        ...items[activityIdx], app_activity: appActivity,
      }
      if (idx === -1) return updated
      items = updated
    }
  }
  if (idx === -1) return items

  const tool = items[idx]
  const existing = (tool.subagent && tool.subagent[taskId]) || null
  const merged = mergeSubagentHelper(existing, event, now)
  if (merged === existing) return items

  const updated = [...items]
  updated[idx] = {
    ...tool,
    subagent: { ...(tool.subagent || {}), [taskId]: merged },
  }
  return updated
}

/**
 * True when two stream items carry identical own-enumerable fields by ===.
 * Nested values (a tool's `sources` array, a question's `answers`/`questions`)
 * compare by reference, so an item that gained or replaced one of those reads
 * as changed and is merged rather than reused — 2a's key still preserves its
 * DOM node, only the props update.
 */
function shallowEqualItem(a, b) {
  if (a === b) return true
  if (!a || !b) return false
  const ka = Object.keys(a)
  const kb = Object.keys(b)
  if (ka.length !== kb.length) return false
  for (const k of ka) {
    if (a[k] !== b[k]) return false
  }
  return true
}

/**
 * Reconcile a catch-up replay (`next`) onto the on-screen stream (`prev`),
 * merging by key so unchanged items keep their object + DOM identity through
 * the commit instead of remounting the whole answer (contract v2 item 2, lever
 * 2c — "return without redraw").
 *
 * The replay is deterministic and in-order, so position k in `next` is the same
 * logical item as position k in `prev`. Tool items additionally require a
 * matching `tool_use_id` (lever 2a) before reusing identity, so a positional
 * collision between two different tools can never silently merge; text/thinking
 * match positionally (until lever 2b gives them a synthetic id). For each
 * replayed item:
 *   - identity matches an on-screen item AND all fields are equal → reuse the
 *     on-screen object, so React skips even a memoized re-render;
 *   - identity matches but fields differ → merge `{...prev, ...next}` (a new
 *     object under the SAME key, so the DOM node survives and only props
 *     update);
 *   - no identity match → take the replayed object (a genuinely new item).
 *
 * Items on-screen but absent from `next` are dropped — catch-up is
 * authoritative, so a steer-dropped or trimmed pre-reconnect segment is never
 * resurrected. Returns `prev` unchanged (same array ref) when nothing changed,
 * making a no-op reconnect commit a complete React bail-out.
 */
export function reconcileStreamItems(prev, next) {
  if (!Array.isArray(next)) return prev
  if (!Array.isArray(prev) || prev.length === 0) return next
  let changed = next.length !== prev.length
  const result = next.map((incoming, k) => {
    const p = prev[k]
    let n = incoming
    if (!p || p.type !== n.type) {
      changed = true
      return n
    }
    if (n.type === 'tool') {
      const bothTagged = p.tool_use_id != null && n.tool_use_id != null
      const bothLegacy = p.tool_use_id == null && n.tool_use_id == null
      const idMatch = bothTagged ? p.tool_use_id === n.tool_use_id : bothLegacy
      if (!idMatch) {
        changed = true
        return n
      }
    }
    if (n.type === 'thinking'
        && k === next.length - 1
        && k === prev.length - 1
        && Number.isFinite(n.lastAt)) {
      // A bounded replay may no longer contain the first delta, while the
      // visible/session snapshot still has the older clock anchor. Only the
      // TRAILING thinking item in BOTH views can still be live. Catch-up can
      // momentarily contain only the first historical thought while the
      // visible snapshot already has prose/tools after it; treating that
      // partial replay tail as live made a completed "Thought for …" counter
      // grow on every reconnect long after that reasoning pass had ended.
      const previousElapsed = thinkingElapsedMs(p, n.lastAt)
      const replayElapsed = thinkingElapsedMs(n, n.lastAt)
      if (previousElapsed > replayElapsed) {
        n = {
          ...n,
          duration_ms: previousElapsed,
          ...(Number.isFinite(p.startedAt) ? { startedAt: p.startedAt } : {}),
        }
      }
    }
    if (shallowEqualItem(p, n)) return p
    changed = true
    // Both say something by a field they no longer have, which a merge would keep.
    if (n.type === 'context_compaction' || n.type === 'work') return n
    return { ...p, ...n }
  })
  return changed ? result : prev
}
