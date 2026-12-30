/* Pure presentation helpers for settled Waiting transcript markers. */

import { goalDependencyOutcomeLabel } from './goalProgress.js'
import { assistantReplyRoot } from './steerContinuity.js'
import { waitConditionLabel } from './waitingPresentation.js'

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0))
  if (total < 60) return `${total}s`
  const minutes = Math.floor(total / 60)
  const remainder = total % 60
  if (minutes < 60) return remainder ? `${minutes}m ${remainder}s` : `${minutes}m`
  const hours = Math.floor(minutes / 60)
  const minuteRemainder = minutes % 60
  return minuteRemainder ? `${hours}h ${minuteRemainder}m` : `${hours}h`
}

const OUTCOMES = {
  met: { kicker: 'Wait completed', tone: 'completed', spoken: 'Completed wait' },
  expired: { kicker: 'Wait reached its deadline', tone: 'attention', spoken: 'Expired wait' },
  failed: { kicker: 'Wait check failed', tone: 'attention', spoken: 'Failed wait' },
  cancelled: { kicker: 'Wait stopped', tone: 'stopped', spoken: 'Stopped wait' },
}

const CLOSED_UNREAD = new Set(['retired_by_goal_outcome', 'withdrawn', 'withdrawn_after_attempt'])

/** Whether a finished wait started the answer it is shown with (it leads it),
 * as the server placed it; otherwise it closes the answer whose wait ended. A
 * page this browser saved before the server said so is read by its outcome. */
export const waitWokeItsAnswer = summary => summary?.woke_answer ?? (summary?.target_kind
  ? summary.result_disposition === 'delivered' && !!summary.received_run_id
  : !!summary && summary.status !== 'cancelled' && !summary.delivery_pending && !CLOSED_UNREAD.has(summary.result_disposition))

/** The waits still owed to this chat, shown above the composer. The running
 * turn's own (`turn_results.carried`) left there for its reply. */
export function owedWaits(runtime) {
  const carried = new Set(runtime?.turn_results?.carried || [])
  return (Array.isArray(runtime?.waits) ? runtime.waits : []).filter(wait => !carried.has(wait.id))
}

/** The reply a turn writes shows what started it from its first moment: the
 * lines the server names for the running turn (`turn_results`) lead its first
 * row until a saved row brings them, in the same place. */
export function withTurnResults(messages, results) {
  if (!results?.wait_summaries?.length) return messages
  const at = messages.findIndex(message => message.role === 'assistant' && !message.hidden
    && assistantReplyRoot(message) === results.run_id)
  if (at < 0) return messages
  const shown = new Set(messages.flatMap(message => message.wait_summaries || []).map(line => line.id))
  const missing = results.wait_summaries.filter(line => !shown.has(line.id))
  if (!missing.length) return messages
  return messages.map((message, index) => (index === at
    ? { ...message, wait_summaries: [...(message.wait_summaries || []), ...missing] } : message))
}

export function waitHistoryViewModel(summary) {
  if (summary?.target_kind) {
    const kicker = goalDependencyOutcomeLabel(summary)
    const isWork = summary.target_kind === 'claim_acquisition'
    const report = isWork ? summary.outcome?.work_report : null
    const condition = isWork ? (report?.purpose || 'Work this Goal was waiting for') : summary.condition
    return { condition, kicker, tone: 'dependency', report,
      ariaLabel: `${isWork ? 'Cross-chat work dependency' : 'Waiting ended'}: ${condition}. ${kicker}`,
      metadata: [isWork && `From ${summary.source_chat_title || 'another chat'}`,
        summary.delivery_pending && 'Result saved · follow-up pending'].filter(Boolean).join(' · ') || null }
  }
  const condition = waitConditionLabel(summary?.description)
  const settledOutcome = OUTCOMES[summary?.status]
  const outcome = summary?.delivery_pending && settledOutcome ? {
    ...settledOutcome,
    kicker: summary.status === 'met' ? 'Condition met · follow-up pending'
      : `${settledOutcome.kicker} · follow-up pending`,
    tone: summary.status === 'met' ? 'met' : settledOutcome.tone,
    spoken: 'Follow-up pending',
  } : settledOutcome
  if (!condition || !outcome) return null
  const count = Number(summary?.checks_count)
  const checks = Number.isInteger(count) && count > 0
    ? `${count} ${count === 1 ? 'check' : 'checks'}`
    : null
  const duration = summary?.duration_seconds != null
    && Number.isFinite(Number(summary.duration_seconds))
    ? formatDuration(summary.duration_seconds)
    : null
  const owner = String(summary?.condition_owner || '').trim() || null
  return {
    condition,
    ...outcome,
    ariaLabel: `${outcome.spoken}: ${condition}`,
    metadata: [owner, checks, duration].filter(Boolean).join(' · '),
  }
}
