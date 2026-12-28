/* Pure presentation helpers for settled Waiting transcript markers. */

import { goalDependencyOutcomeLabel } from './goalProgress.js'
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

/** New receipts distinguish a waking delivery from a Goal outcome. Older
 * summaries lack that distinction, so retain their historical placement. */
export function waitWokeItsAnswer(summary) {
  if (summary?.target_kind) return summary.result_disposition === 'delivered' && !!summary.received_run_id
  if (summary?.result_disposition === 'retired_by_goal_outcome'
    || summary?.result_disposition === 'withdrawn'
    || summary?.result_disposition === 'withdrawn_after_attempt') return false
  if (summary?.result_disposition === 'delivered'
    || summary?.result_disposition === 'scheduled') return true
  // legacy_consumed and absent dispositions cannot identify a receiving run.
  return summary?.status !== 'cancelled' && !summary?.delivery_pending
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
