/* Present hidden same-run interruptions as one reply without rewriting source rows. */
import { isActivityBlock, storedBlockRange, withStoredBlockIndex } from './peerTimeline.js'
import { waitWokeItsAnswer } from './waitHistory.js'
import { assistantAnchorKey, messageKey } from '../../lib/chatDetailCache.js'
import { assistantReplyRoot, isHiddenReplyCarrier, projectSteerContinuationMessage, projectSteerPrefixMessage } from './steerContinuity.js'
import { splitSteerMarkdown } from './markdown/steerMarkdownRange.js'

/** A row key no other row in this render uses. Two rows with one React key
 * are not reconciled: React keeps the stale node and adds another copy of the
 * row on every render until the list remounts. */
function uniqueRowKey(row, { offset, activeIndex, activeKey, displayKeys, usedKeys }) {
  if (row.index === activeIndex && activeKey) return activeKey
  const ownKey = messageKey(row.message, offset + row.index)
  const preferred = displayKeys.get(row.message.id) || ownKey
  let key = usedKeys.has(preferred) ? ownKey : preferred
  if (usedKeys.has(key)) key = `${ownKey}:${offset + row.index}`
  usedKeys.add(key)
  return key
}

/** Groups retain every source row/index, including the invisible delivery carriers.
 * Only a committed hidden steer can connect two explicit same-run identities. */
const EMPTY_NOTES = Object.freeze([])
const sameNotes = (a, b) => a === b || (a.length === b.length && a.every((note, index) => note === b[index]))

export function assistantReplyGroups(messages, { offset = 0, slots = new Map(), activeIndex = -1, activeKey, displayKeys = new Map(), previousGroups = null } = {}) {
  const groups = new Map()
  // The active row keeps its scroll-anchor key; any other row that would
  // repeat a key falls back to its own identity.
  const usedKeys = new Set(activeIndex >= 0 && activeKey ? [activeKey] : [])
  const previousByKey = new Map()
  if (previousGroups) {
    for (const old of previousGroups.values()) previousByKey.set(old.rows[0].key, old)
  }
  for (let start = 0; start < messages.length; start += 1) {
    const first = messages[start]
    if (first?.role !== 'assistant' || first.hidden) continue
    const rows = [{ message: first, index: start, notes: EMPTY_NOTES }]
    const root = assistantReplyRoot(first)
    let end = start
    while (root) {
      let next = end + 1
      let sawCarrier = false
      const notes = []
      while (next < messages.length) {
        const carrier = messages[next]
        if (!isHiddenReplyCarrier(carrier, root)) break
        sawCarrier = true
        notes.push(...(slots.get(next) || []))
        next += 1
      }
      const candidate = messages[next]
      if (!sawCarrier || assistantReplyRoot(candidate) !== root) break
      notes.push(...(slots.get(next) || []))
      rows.push({ message: candidate, index: next, notes: notes.length ? notes : EMPTY_NOTES })
      end = next
    }
    const lastVisibleIndex = rows.findLast(row => !row.message.hidden)?.index ?? -1
    const keyedRows = rows.map(row => ({
      ...row,
      key: uniqueRowKey(row, { offset, activeIndex, activeKey, displayKeys, usedKeys }),
      anchorKey: assistantAnchorKey(offset + row.index),
    }))
    // Physical indices shift on prepend, but the persisted message and its
    // absolute keys do not. Keep the expensive reply projection's inputs by
    // identity while still publishing current indices for active-row lookup.
    const prior = previousByKey.get(keyedRows[0].key)
    const priorRows = prior?.presentationRows
    const samePresentation = priorRows?.length === keyedRows.length
      && keyedRows.every((row, index) => {
        const old = priorRows[index]
        return old.message === row.message && old.key === row.key
          && old.anchorKey === row.anchorKey && sameNotes(old.notes, row.notes)
      })
    const presentationRows = samePresentation ? priorRows : keyedRows.map(
      ({ message, key, anchorKey, notes }) => ({ message, key, anchorKey, notes }),
    )
    // A group nothing changed or moved stays the same object, so a refresh of
    // the list redraws only the replies it changed.
    const samePlace = samePresentation && prior.start === start && prior.end === end
      && prior.lastVisibleIndex === lastVisibleIndex
      && keyedRows.every((row, index) => prior.rows[index].index === row.index)
    const group = samePlace ? prior
      : { start, end, lastVisibleIndex, rows: keyedRows, presentationRows }
    for (let index = start; index <= end; index += 1) groups.set(index, group)
    start = end
  }
  return groups
}

/** Whether the running run's reply already ends the transcript in activity:
 *  the last visible row is an assistant row of `runningRoot` whose last block
 *  is activity and that ends in no finished Goal or Wait outcome (which
 *  presentAssistantActivity never joins across), followed only by hidden
 *  carriers that join it (the same proof as assistantReplyGroups). The
 *  segment that run opens next, still empty, belongs to that reply and its
 *  first activity extends that stretch, so the stretch shows the turn working
 *  (presentAssistantActivity's live mark) instead of the turn's own Thinking
 *  row, which would paint a separate row that collapses into the stretch at
 *  the segment's first event. */
export function runningReplyAtTail(messages, lastVisibleIndex, runningRoot) {
  const last = messages[lastVisibleIndex]
  if (!runningRoot || assistantReplyRoot(last) !== runningRoot) return false
  const blocks = last.blocks || []
  const tail = blocks.findLast(block => !(block?.type === 'text' && !block.content?.trim()))
  if (!isActivityBlock(tail) || hasTrailingOutcome(last)) return false
  for (let index = lastVisibleIndex + 1; index < messages.length; index += 1) {
    if (!isHiddenReplyCarrier(messages[index], runningRoot)) return false
  }
  return true
}

/** Whether a reply has shown only the turn's opening rows so far: activity
 *  (thinking, tools, helper results) and compaction notices, and none of its
 *  prose or any other block yet. While its turn runs, such a reply directly
 *  below the block of open requests is drawn in the slot the asking message's
 *  footer held (OwnerRequestsPanel.css, --owner-block-slot), so the turn's
 *  first rows replace that footer without moving the block; its first text
 *  ends this. A row with no blocks is read by its content, as it renders. */
export function replyOpening(messages) {
  return messages.some(msg => !msg.hidden) && messages.every(msg => msg.hidden || (
    Array.isArray(msg.blocks) && msg.blocks.length
      ? msg.blocks.every(block => isActivityBlock(block) || block?.type === 'context_compaction')
      : !String(msg.content || '').trim()))
}

/** The selected source already paints its question; only parallel saved rows dedup it. */
export function replyQuestionSuppression(questionKeys, activeRowIndex, rowIndex) {
  return rowIndex === activeRowIndex ? null : questionKeys
}

const sourceBlocks = message => Array.isArray(message.blocks) && message.blocks.length
  ? message.blocks : message.content ? [{ type: 'text', content: message.content }] : []

function hasTextPosition(notes, block, index) {
  return notes?.some(note => {
    const position = note.display_position
    return position?.text_offset > 0 || position?.block_index === (block.raw_index ?? index)
  })
}

// Memoized blocks compare media_dimensions by identity, so a join must return
// the same object on every recompute while its inputs are unchanged.
const joinedMediaDimensions = new WeakMap()

/** Media sizes for text joined from two rows; the later row wins for a shared path. */
function joinMediaDimensions(earlier, later) {
  if (!later || later === earlier) return earlier
  if (!earlier) return later
  let byLater = joinedMediaDimensions.get(earlier)
  if (!byLater) {
    byLater = new WeakMap()
    joinedMediaDimensions.set(earlier, byLater)
  }
  let joined = byLater.get(later)
  if (!joined) {
    joined = { ...earlier, ...later }
    byLater.set(later, joined)
  }
  return joined
}

/** Extend only an exact replay across an otherwise empty display seam. Real
 * thoughts/tools/timeline beats retain their position and existing safe cuts.
 * All rows keep their original keys and activity coordinates for restoration. */
export function presentAssistantReply(rows, { activeIndex = -1, positions = new Map() } = {}) {
  const presented = rows.map((row, index) => ({ ...row, message: index === 0 ? row.message
    : projectSteerContinuationMessage(rows[index - 1].message, row.message, { active: index === activeIndex }) }))
  // Resolve formatting before joining prose, while each source interval is intact.
  for (let index = presented.length - 1; index > 0; index -= 1) {
    presented[index - 1].message = projectSteerPrefixMessage(presented[index - 1].message, presented[index].message)
  }
  let textOwner = null
  for (let index = 1; index < presented.length; index += 1) {
    const previous = rows[index - 1].message
    const current = rows[index].message
    const projected = presented[index].message
    const replay = projected?.steer_replay
    const before = sourceBlocks(previous)
    const after = sourceBlocks(current)
    const terminalIndex = before.length - 1
    const terminal = before[terminalIndex]
    const canJoin = replay && replay.text.startsWith(replay.prefix)
      && replay.textIndex === 0 && terminal?.type === 'text'
      && !previous.goal_summaries?.length && !previous.wait_summaries?.length
      && !current.continuation_reason && !current.wait_summaries?.length
      && !rows[index].notes.length
      && !hasTextPosition(positions.get(previous.id), terminal, terminalIndex)
      && !hasTextPosition(positions.get(current.id), after[0], 0)
    if (canJoin) {
      const owner = textOwner && terminalIndex === 0
        ? textOwner : { row: index - 1, block: terminalIndex }
      const ownerMessage = presented[owner.row].message
      const ownerBlocks = [...sourceBlocks(ownerMessage)]
      ownerBlocks[owner.block] = {
        ...ownerBlocks[owner.block], content: replay.text,
        markdown_range: replay.prefixRange?.source !== replay.text
          ? splitSteerMarkdown(replay.prefixRange?.source, replay.text.length)?.before : undefined,
        reply_live_text: index === activeIndex && after.length === 1,
      }
      // The owner now shows the later row's text, so it needs that row's
      // image sizes too.
      presented[owner.row].message = {
        ...ownerMessage, blocks: ownerBlocks,
        media_dimensions: joinMediaDimensions(ownerMessage.media_dimensions, current.media_dimensions),
      }
      const nextBlocks = [...sourceBlocks(projected)]
      nextBlocks[0] = { ...nextBlocks[0], content: '', source_text_offset: replay.sourceOffset + replay.text.length }
      presented[index].message = {
        ...projected, blocks: nextBlocks, content: '',
        reply_text_owner_key: presented[owner.row].key,
      }
      textOwner = after.length === 1 ? owner : null
    } else {
      textOwner = null
    }
  }
  return presented
}

// Message-level cards with their own decided treatment (see isAgentWorkBlock):
// a continuation cause or Wait wake opens a fragment, a Goal outcome or ended
// Wait closes one. Activity never joins across them.
const hasLeadingCause = message => message.continuation_reason
  || message.wait_summaries?.some(waitWokeItsAnswer)
const hasTrailingOutcome = message => message.goal_summaries?.length
  || message.wait_summaries?.some(wait => !waitWokeItsAnswer(wait))

/** The rows are already one proven reply, with live/DB sources selected.
 * Move only each leading activity seam; retain every source row and coordinate.
 * The tail owner can precede empty anchors, but never an intervening outcome. */
export function presentAssistantActivity(rows, { activeIndex = -1, positions: sourcePositions = new Map() } = {}) {
  const positions = new Map(sourcePositions)
  const presented = rows.map((row, index) => {
    if (index !== activeIndex || !row.message.blocks?.length) return { ...row }
    const blocks = [...row.message.blocks]
    const last = blocks.findLastIndex(block => !(block.type === 'text' && !block.content?.trim()))
    if (last < 0 || !isActivityBlock(blocks[last])) return { ...row }
    blocks[last] = { ...blocks[last], reply_activity_live: true }
    return { ...row, message: { ...row.message, blocks } }
  })
  let tailOwner = 0
  for (let index = 1; index < presented.length; index += 1) {
    const target = presented[tailOwner].message
    const candidate = presented[index].message
    const targetBlocks = target.blocks || []
    const candidateBlocks = candidate.blocks || []
    if (rows[index].notes.length || hasTrailingOutcome(rows[index - 1].message)
        || hasLeadingCause(candidate) || !isActivityBlock(targetBlocks.at(-1))
        || !isActivityBlock(candidateBlocks[0])) {
      tailOwner = index
      continue
    }
    let end = 0
    while (end < candidateBlocks.length && isActivityBlock(candidateBlocks[end])) end += 1
    const stored = candidateBlocks.map(withStoredBlockIndex)
    const leading = stored.slice(0, end)
    presented[tailOwner].message = { ...target, blocks: [...targetBlocks,
      ...leading.filter(block => block.type !== 'text').map(block => ({
        ...block, source_message_id: block.source_message_id ?? candidate.id,
      })),
    ] }
    const boundary = leading.reduce((at, block) => Math.max(at, storedBlockRange(block)?.end ?? 0), 0)
    const notes = positions.get(candidate.id) || []
    const moving = notes.filter(note => {
      const at = note.display_position?.block_index
      return Number.isInteger(at) && (at < boundary || (end === stored.length && at === boundary))
    })
    if (moving.length) {
      positions.set(target.id, [...(positions.get(target.id) || []), ...moving.map(note => ({
        ...note, display_position: { ...note.display_position, assistant_message_id: target.id,
          source_message_id: note.display_position.source_message_id ?? candidate.id },
      }))])
      const staying = notes.filter(note => !moving.includes(note))
      if (staying.length) positions.set(candidate.id, staying)
      else positions.delete(candidate.id)
    }
    const remaining = stored.slice(end)
    presented[index].message = { ...candidate, blocks: remaining,
      content: remaining.length ? candidate.content : '' }
    if (remaining.length) tailOwner = index
  }
  return { rows: presented, positions }
}
