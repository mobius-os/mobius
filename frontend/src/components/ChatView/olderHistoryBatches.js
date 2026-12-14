// Partition a fetched history page without splitting a displayed message group.
import { assistantReplyGroups } from './assistantReplies.js'
import { ownerMessageBatch } from './chatRuntimeState.js'

// A cut through a displayed reply or provider owner batch would temporarily
// change its identity/presentation. `safeCut(index)` is true when a boundary
// may fall just before `combined[index]`.
function displayGroupCuts(combined, offset) {
  const groups = assistantReplyGroups(combined, { offset })
  return index => {
    const left = groups.get(index - 1)
    if (left && left === groups.get(index)) return false
    const batch = ownerMessageBatch(combined, index - 1)
      || ownerMessageBatch(combined, index)
    return !batch || batch.end < index || batch.start >= index
  }
}

// Build newest-first contiguous prefixes for a page prepended above `visible`.
export function olderHistoryBatches(older, visible, offset, targetSize = 5) {
  if (!older.length) return []
  const combined = [...older, ...visible]
  const safeCut = displayGroupCuts(combined, offset)
  const batches = []
  let end = older.length
  while (end > 0) {
    let start = Math.max(0, end - targetSize)
    if (start > 0 && !safeCut(start)) {
      // Prefer a slightly smaller batch. An indivisible group may exceed the
      // target, in which case paint it whole rather than corrupt its display.
      let later = start + 1
      while (later < end && !safeCut(later)) later += 1
      if (later < end) start = later
      else {
        let earlier = start - 1
        while (earlier > 0 && !safeCut(earlier)) earlier -= 1
        start = earlier
      }
    }
    batches.push({ rows: older.slice(start, end), offset: offset + start })
    end = start
  }
  return batches
}

// Build oldest-first contiguous suffixes for a page appended below `visible`
// (a window detached from the latest message paging forward). `offset` is the
// window's offset, so each batch commits without moving rows above it. The
// final batch is never held back: the end of the page is always a safe cut,
// even when the next page will continue the same reply.
export function newerHistoryBatches(newer, visible, offset, targetSize = 5) {
  if (!newer.length) return []
  const combined = [...visible, ...newer]
  const safeCut = displayGroupCuts(combined, offset)
  const batches = []
  let start = visible.length
  while (start < combined.length) {
    let end = Math.min(combined.length, start + targetSize)
    if (end < combined.length && !safeCut(end)) {
      let earlier = end - 1
      while (earlier > start && !safeCut(earlier)) earlier -= 1
      if (earlier > start) end = earlier
      else {
        let later = end + 1
        while (later < combined.length && !safeCut(later)) later += 1
        end = later
      }
    }
    batches.push({ rows: combined.slice(start, end) })
    start = end
  }
  return batches
}

// What a fetched newer page (`?after=`) may do to the window it was requested
// for. 'stale': the window moved on (jump to latest, a send, another page),
// so drop it. 'rewritten': the transcript no longer continues at `after`, so
// install the latest page rather than guess at a splice. 'extend': append it.
export function newerPageOutcome({ after, detached, windowEnd, pageOffset }) {
  if (!detached || windowEnd !== after) return 'stale'
  return pageOffset === after ? 'extend' : 'rewritten'
}
