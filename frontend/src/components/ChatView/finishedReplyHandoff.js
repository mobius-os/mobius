import { assistantReplyRoot } from './steerContinuity.js'
import { assistantStreamCoversMessage, promoteAssistantStream } from './streamPromotion.js'

const replyRootOf = id => assistantReplyRoot({ role: 'assistant', id })

/** The transcript with the reply on screen kept in it, for when another reply
 * is about to take over the live stream (a restart resumed in a new run, or an
 * answer started one) before a read has brought this one's saved copy. A copy
 * the server ended, or one that holds more, stays as it is. */
export function keepPaintedReply(messages, { items, assistantMessageId }) {
  const saved = messages.find(row => row?.role === 'assistant' && row.id === assistantMessageId)
  if (saved && (saved.run_ended_ts != null || !assistantStreamCoversMessage(saved, items))) return messages
  return promoteAssistantStream(messages, { items, assistantMessageId })
}

/** Hold a reply kept that way until a read shows how it ended: its end was
 * missed, so any saved end is it. A part of a reply that goes on in its next
 * part (a message was sent into it) is not held: the server saved it whole
 * before that part began, and it ends only with the run. */
export function beginKeptReplyHandoff(replyId, nextId, messages, runId = null, keptAt = Date.now()) {
  if (nextId && replyRootOf(nextId) === replyRootOf(replyId)) return null
  const message = (messages || []).findLast(row => row?.role === 'assistant' && row?.id === replyId)
  return message ? { replyId, runId, endedAt: keptAt, endUnknown: true, message } : null
}

// Only a row promoted from this tab's terminal stream may own a handoff.
// Saved history with run_ended_ts is never evidence of a pending handoff.
// A handoff lives in one chat's view, which is mounted per chat (keyed by
// its id), so it never meets another chat's rows.
export function beginFinishedReplyHandoff(replyId, messages, runId = null) {
  const message = (messages || []).findLast(row => row?.role === 'assistant' && row?.id === replyId && row?.run_ended_ts)
  return message ? { replyId, runId, endedAt: Number(message.run_ended_ts), message } : null
}

/** Reconcile one promoted reply, never the whole transcript. The backend
 * commits the final assistant row before ending its run; detail projects that
 * run's end onto the row from the same read snapshot. Thus a same-id row with
 * an end marker at least as new as ours is canonical even if its wording was
 * corrected. A missing/nonterminal row is not a persistence acknowledgement. */
export function reconcileFinishedReplyHandoff(handoff, { serverMessages, mergedMessages, serverRunId = null }) {
  if (!handoff) return { handoff: null, messages: mergedMessages }
  const server = (serverMessages || []).find(row => row?.role === 'assistant' && row?.id === handoff.replyId)
  const acknowledged = handoff.endUnknown ? server?.run_ended_ts != null
    : Number(server?.run_ended_ts) >= handoff.endedAt
  if (acknowledged) return { handoff: null, messages: mergedMessages }
  // A different physical run is an explicit replacement boundary. A hidden
  // continuation with a later timestamp is not: it cannot prove this reply
  // was saved, so it must never erase the painted prose.
  if ((serverRunId && handoff.runId && serverRunId !== handoff.runId)
      || (serverMessages || []).some(row => row?.role === 'assistant' && row?.id !== handoff.replyId
        && Number(row.run_ended_ts || row.ts) > handoff.endedAt)) {
    return { handoff: null, messages: mergedMessages }
  }
  const messages = [...mergedMessages]
  const at = messages.findIndex(row => row?.role === 'assistant' && row?.id === handoff.replyId)
  if (at >= 0) {
    messages[at] = { ...messages[at], content: handoff.message.content,
      blocks: handoff.message.blocks, run_ended_ts: handoff.message.run_ended_ts }
  } else {
    // The reply belongs where it started, before rows written during its run.
    const startedAt = Number(handoff.message.ts ?? handoff.endedAt)
    const later = messages.findIndex(row => Number(row?.ts) > startedAt)
    messages.splice(later < 0 ? messages.length : later, 0, handoff.message)
  }
  return { handoff, messages }
}
