import { retainNewerOwnerEnvelope } from '../../lib/ownerProjectionEnvelope.js'
import { RESOURCE_PAUSE_KINDS } from './waitingPresentation.js'

function samePendingMessages(current, next) {
  if (current === next) return true
  if (!Array.isArray(current) || !Array.isArray(next)) return false
  if (current.length !== next.length) return false
  for (let i = 0; i < current.length; i += 1) {
    if (current[i] === next[i]) continue
    if (JSON.stringify(current[i]) !== JSON.stringify(next[i])) return false
  }
  return true
}

export const EMPTY_BACKGROUND_HELPERS = Object.freeze({
  count: 0,
  items: Object.freeze([]),
})

export function normalizeBackgroundHelpers(value) {
  if (!value || typeof value !== 'object') return EMPTY_BACKGROUND_HELPERS
  const items = Array.isArray(value.items) ? value.items : []
  const count = Number.isInteger(value.count) && value.count >= items.length
    ? value.count
    : items.length
  const withGoal = value.with_goal
  if (count === 0 && items.length === 0 && !withGoal) return EMPTY_BACKGROUND_HELPERS
  return { count, items, ...(withGoal ? { with_goal: withGoal } : {}) }
}

/** Distinguish an eligible automatic handoff from an owner barrier or recovery. */
export function classifyChatHandoff({
  turnActive = false,
  ownerInput = false,
  waits = [],
  resourcePause = null,
  autoResumeEnabled = false,
  authoritativeHandoff = null,
} = {}) {
  if (ownerInput) return 'owner_input'
  if (turnActive) return 'working'
  if (authoritativeHandoff?.kind) return authoritativeHandoff.kind
  const blockers = (Array.isArray(waits) ? waits : [])
    .filter(wait => wait?.delivery_pending)
    .map(wait => wait.resume_blocker)
  if (blockers.includes('owner_input')) return 'owner_input'
  if (blockers.some(blocker => ['manual_resume', 'resume_failed', 'restart'].includes(blocker))) return 'recovery'
  const eligibleWait = (Array.isArray(waits) ? waits : []).some(wait =>
    !wait?.delivery_pending || [
      null, 'platform_restart', 'restoring_edits', 'provider_park', 'live_turn',
    ].includes(wait.resume_blocker),
  )
  const kind = resourcePause?.pause?.kind
  const eligibleResource = RESOURCE_PAUSE_KINDS.has(kind)
    || (['rate_limit', 'usage_limit', 'limit'].includes(kind) && autoResumeEnabled)
  if (eligibleWait || eligibleResource) {
    return 'automatic'
  }
  return 'none'
}

function runtimeFieldMatches(current, field, value) {
  if (field === 'pending_messages') {
    return samePendingMessages(current?.pending_messages || [], value || [])
  }
  if (
    field === 'goal'
    || field === 'handoff'
    || field === 'chatInfo'
    || field === 'background_helpers'
  ) {
    const empty = field === 'background_helpers'
      ? EMPTY_BACKGROUND_HELPERS
      : null
    const currentValue = current?.[field] || empty
    const nextValue = value || empty
    if (currentValue === nextValue) return true
    return JSON.stringify(currentValue) === JSON.stringify(nextValue)
  }
  // Waits and owner requests arrive as a fresh array every response, so a
  // reference compare would defeat the skip guard and persist the whole chat
  // again.
  if (field === 'waits' || field === 'owner_requests') {
    const currentValue = current?.[field] || []
    const nextValue = value || []
    if (currentValue === nextValue) return true
    return JSON.stringify(currentValue) === JSON.stringify(nextValue)
  }
  return current?.[field] === value
}

/**
 * Patch the persisted chat cache only when a runtime field genuinely changes.
 *
 * TanStack Query publishes an `updated` event even when setQueryData's updater
 * returns the existing object. The IndexedDB persister listens to that event
 * and serializes the whole persisted cache, including chat transcripts. The
 * runtime fallback poll therefore has to skip setQueryData itself—not merely
 * rely on structural sharing—when the server repeats the same state.
 */
export function updateChatRuntimeCache(queryClient, queryKey, patch) {
  const current = queryClient.getQueryData(queryKey)
  const merged = retainNewerOwnerEnvelope(current, { ...(current || {}), ...patch })
  const fields = Object.keys(merged).filter(field => field in patch || field.startsWith('owner_'))
  if (
    current
    && fields.every(field => runtimeFieldMatches(current, field, merged[field]))
  ) {
    return
  }

  queryClient.setQueryData(queryKey, existing => ({
    ...(existing || {}),
    ...merged,
  }))
}
