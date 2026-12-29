import { lazy, Suspense, useId } from 'react'
import { StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { formatResetTime, isProviderLimitPause, pauseTiming } from './resetTime.js'
import LifecycleIcon from './LifecycleIcon.jsx'
import { ChevronRight, Clock, ExclamationMarkCircle, Pause, Warning } from '@openai/apps-sdk-ui/components/Icon'
import MessageCopyButton from './MessageCopyButton.jsx'
import { isResourcePause } from './waitingPresentation.js'
import { useMinuteNow } from './countdownClock.js'
import { providerInfoFor } from './providerRegistry.jsx'
import { canBuyCredits } from '../../lib/nativePurchases.js'
import { isOwnerWorkspace } from '../../lib/workspaceStorage.js'
import Notice from '../ui/Notice.jsx'

// Few chats ever wait for a retry, so its switch (and the library behind it)
// downloads when one does. If it can't, the browser's own does the same.
const Switch = lazy(() => import('@openai/apps-sdk-ui/components/Switch').then(
  ({ Switch: SdkSwitch }) => ({ default: SdkSwitch }),
  () => ({ default: PlainSwitch }),
))
function PlainSwitch({ onCheckedChange, ...props }) {
  return <input type="checkbox" role="switch" onChange={onCheckedChange} {...props} />
}

// The single renderer for the error/pause/park card family. MsgContent consumes
// both persisted blocks and the converted live stream, so source selection
// cannot change this card's classification. When the live path had a separate
// renderer, a benign pause flashed danger-red until promotion. Any future field
// that changes how the card reads must land here.
//
// Classification, all from the single `pause` descriptor: a provider-limit
// park carries `pause.kind='usage_limit'` or `rate_limit`. Its check_at is a
// bounded retry clock, not proof of a provider reset. A restart pause carries
// `pause.kind='restart'`
// without a reset time and reads "Paused". Both are WAIT
// states (any `pause`) and get the soft `.chat__text--parked` treatment; the
// danger-red "Error" card is reserved for genuine failures (no `pause`). Old
// persisted blocks predate `pause` and fall back to the error rendering.
// A platform-resource wait (memory, storage) carries a check time but is not a
// quota: Möbius continues it by itself, so it
// reads as "Waiting" and never offers the auto-continue toggle.
export function errorCardViewModel(block) {
  const credits = block.pause?.kind === 'credits'
  const resourceWait = isResourcePause(block)
  const modelCapacity = block.pause?.kind === 'model_capacity'
  const modelCapacityExhausted = block.pause?.kind === 'model_capacity_exhausted'
  // The provider's safety check declined this conversation on this model.
  // Time does not change that outcome, so it is never presented as a retry.
  const providerRefusal = block.pause?.kind === 'provider_refusal'
  const { checkAt, resetAt } = pauseTiming(block.pause)
  const parked = isProviderLimitPause(block.pause) || (!!checkAt && !block.pause?.kind)
  // Old saved handoff notes lacked the pause descriptor. Recognize only
  // that exact producer's prefix; unrelated resumable errors remain errors.
  // `goal_settlement_unfinished` is the writer's code for the same handoff
  // when bounded Goal settlement could not continue on its own.
  const goalHandoff = block.pause?.kind === 'goal_handoff'
    || block.code === 'goal_settlement_unfinished' || (
      !block.pause && block.resumable === true && block.message?.startsWith(
        'This Goal paused repeatedly without a visible owner for the next action.',
      )
    )
  const settlementRecovery = block.code === 'goal_settlement_unfinished'
  const benign = !!block.pause || goalHandoff
  // The shared Notice tone: a failure is an error; a limit, busy model,
  // refusal or missing credits needs the owner's attention (warning); a
  // restart, resource wait or Goal handoff is calm information.
  const tone = !benign ? 'error'
    : (credits || parked || modelCapacity || modelCapacityExhausted || providerRefusal) ? 'warning'
    : 'info'
  return {
    credits,
    parked,
    modelCapacity,
    modelCapacityExhausted,
    providerRefusal,
    resourceWait,
    goalHandoff,
    settlementRecovery,
    benign,
    tone,
    className: `chat__text--error${benign ? ' chat__text--parked' : ''}`,
    label: settlementRecovery ? 'Work interrupted' : credits ? 'Credits needed' : goalHandoff ? 'Goal paused' : providerRefusal ? 'Model declined' : modelCapacityExhausted ? 'Model still busy' : modelCapacity ? 'Model busy' : parked ? 'Rate limit' : (resourceWait ? 'Waiting' : (block.pause ? 'Paused' : 'Error')),
    checkLabel: formatResetTime(checkAt),
    resetLabel: parked ? formatResetTime(resetAt) : null,
  }
}

// Credits belong to the provider account, which may be a shared workspace
// someone else manages, so name it and offer both routes to a refill, or none
// where Möbius may not point to buying credits.
export function creditsCopy(provider, forSale = canBuyCredits()) {
  const where = provider ? `Your ${providerInfoFor(provider).label} workspace` : 'Your workspace'
  const next = forSale
    ? 'Add credits, or ask whoever manages that workspace, then Resume.'
    : 'Resume once it has credits again.'
  return `${where} is out of credits. Your progress is saved. ${next}`
}

// The refusal card names only the moves this viewer is actually offered: the
// model picker can be hidden, and a fresh session (the /compact handoff) is
// owner lifecycle control that a chat embed or shared-workspace guest lacks.
export function canStartRefusalFreshSession({
  embedded = false,
  ownerWorkspace = isOwnerWorkspace(),
} = {}) {
  return !embedded && ownerWorkspace
}

// Continuing past the disk or process floor risks the whole installation, so
// the server accepts it only from its owner. Being allowed to manage a chat is
// not enough: a project member may condense their own chat, never lift a floor.
export function canContinuePastResourceFloor({
  embedded = false,
  ownerWorkspace = isOwnerWorkspace(),
} = {}) {
  return !embedded && ownerWorkspace
}

export function refusalActionSentence({ switchModel = false, freshSession = false } = {}) {
  if (switchModel && freshSession) {
    return 'Switch model, then Resume, or start a fresh session from a summary of this chat.'
  }
  if (switchModel) return 'Switch model, then Resume.'
  if (freshSession) return 'Start a fresh session from a summary of this chat.'
  return ''
}

// The next retry, read at a glance: the bare clock when it is today, the day
// and clock otherwise ("Tomorrow 09:00", "11th Sep 2026, 13:40").
export function retryClockLabel(iso) {
  const label = formatResetTime(iso)
  if (!label) return null
  if (label.startsWith('today at ')) return label.slice('today at '.length)
  if (label.startsWith('tomorrow at ')) return `Tomorrow ${label.slice('tomorrow at '.length)}`
  return label
}

// The next retry of a queued card on one line: when, and the auto-continue
// policy that acts on it.
export function RetryNextRow({ retryAt, autoResumeControl }) {
  // "Tomorrow 09:00" becomes "09:00" at midnight, and nothing else re-renders
  // an idle chat.
  useMinuteNow(!!retryAt)
  const switchId = useId()
  return (
    <div className="chat__retry-next">
      <div className="chat__retry-next-when">
        <span className="chat__retry-next-label">Next retry</span>{' '}
        <span className="chat__retry-next-time">{retryClockLabel(retryAt) || 'Automatic'}</span>
      </div>
      {autoResumeControl && (
        <div className="chat__retry-auto">
          <label className="chat__retry-next-label" htmlFor={switchId}>
            {autoResumeControl.saving ? 'Saving…' : 'Auto-continue'}
          </label>
          <Suspense fallback={<span className="chat__retry-switch-space" />}>
            <Switch
              className="chat-policy-switch"
              id={switchId}
              checked={!!autoResumeControl.enabled}
              onCheckedChange={() => autoResumeControl.onToggle()}
              disabled={!!autoResumeControl.saving}
            />
          </Suspense>
        </div>
      )}
    </div>
  )
}

// `children` is the slot for surface-specific affordances — MsgContent
// appends its tail-gated Resume button there; the live surface renders none
// (a terminal error promotes within the same breath, and the button's
// tail-only gate is a persisted-transcript concept).
export default function ErrorCard({
  block,
  autoResume = false,
  manualRecovery = false,
  resetElapsed = false,
  recoveryCredit = null,
  refusalActions = null,
  // The auto-continue policy of a queued retry ({ enabled, saving, error,
  // onToggle }), shown beside the next retry time it governs. Only the owner
  // of the tail card gets it; the action bar then leaves it out.
  autoResumeControl = null,
  cardRef,
  children,
}) {
  const vm = errorCardViewModel(block)
  const recoveryTitle = vm.providerRefusal
    ? 'This model declined to continue'
    : vm.modelCapacity
    ? !manualRecovery
      ? (vm.checkLabel ? `Trying again ${vm.checkLabel}` : 'Trying again shortly')
      : 'Model recovery needs attention'
    : vm.parked
    ? autoResume
      ? 'Waiting for provider'
      : resetElapsed
        ? 'Ready to retry'
        : 'Provider limit reached'
    : null
  const recoveryCopy = vm.providerRefusal
    ? ['Its safety check stopped this turn, so retrying the same conversation on this model usually fails again. Your work is saved.', refusalActionSentence(refusalActions || {})].filter(Boolean).join(' ')
    : vm.modelCapacity
    ? !manualRecovery
      ? 'Your work is safe. Möbius will retry with increasing pauses, up to five times. If the model stays busy, you can choose another model and Resume.'
      : 'Automatic model recovery is unavailable. Choose another model and Resume your saved work.'
    : vm.parked
    ? autoResume
      // The scheduler retries at a check time, which can come before the provider
      // has reset (or with no known reset at all), so promise a retry, not a result.
      ? 'Your work is saved. Möbius will retry automatically; the provider may still be limited.'
      : resetElapsed
        ? 'Your work is safe. You can retry now; the provider may still be limited.'
        : recoveryCredit?.label
          ? `Your work is safe. ${recoveryCredit.label}. Continuing now may use it.`
          : 'Your work is safe. Turn on auto-continue, or try again manually.'
    : null
  // A queued retry names the check time once, in its retry row. The copy adds
  // only what that row cannot say: the credit note, an unknown reset, or a
  // provider reset that differs from that check.
  const queued = vm.parked && autoResume
  const queuedNote = queued ? [
    recoveryCredit?.label ? `${recoveryCredit.label}.` : null,
    !vm.resetLabel
      ? 'Provider reset time unknown.'
      : vm.resetLabel !== vm.checkLabel ? `Provider reports the limit resets ${vm.resetLabel}.` : null,
  ].filter(Boolean).join(' ') : ''
  const technicalDetails = block.message && (
    <details className="chat__recovery-details">
      <summary>
        <ChevronRight
          className="chat__recovery-details-chevron"
          width={14}
          height={14}
          aria-hidden="true"
        />
        Technical details
      </summary>
      {/* Provider payloads sometimes carry useful quota links. Keep
          them available without making internal codes the headline. */}
      <StandardMarkdown text={block.message} />
    </details>
  )
  return (
    <Notice
      tone={vm.tone}
      className={vm.className + (vm.parked ? ' chat__text--limit' : '') + (queued ? ' chat__text--queued' : '')}
      noticeRef={cardRef}
      // A queued provider-limit card carries the warning mark, not a clock:
      // its retry row is where the time lives. Every other card keeps the
      // shared Notice icons.
      icon={<LifecycleIcon>{queued
        ? <ExclamationMarkCircle width={18} height={18} />
        : vm.parked || vm.resourceWait
          ? <Clock width={18} height={18} />
          : vm.benign ? <Pause width={18} height={18} />
            : <Warning width={18} height={18} />}</LifecycleIcon>}
    >
      {/* Keep the announced status body separate from interactive children.
          Otherwise a switch update or nested save alert makes the atomic
          status region re-announce the whole rate-limit card. */}
      <div
        className="chat__error-status"
        role={vm.benign ? undefined : 'alert'}
      >
        {vm.parked || vm.modelCapacity || vm.providerRefusal ? (
          <>
            <div className="chat__recovery-title">{recoveryTitle}</div>
            <div className="chat__recovery-copy">
              {queuedNote ? `${recoveryCopy} ${queuedNote}` : recoveryCopy}
            </div>
            {!queued && vm.parked && <div className="chat__recovery-copy">
              {vm.resetLabel ? `Provider reports the limit resets ${vm.resetLabel}.` : 'Provider reset time unknown.'}
              {vm.checkLabel ? ` Next retry check ${vm.checkLabel}.` : ''}
            </div>}
            {!queued && technicalDetails}
          </>
        ) : vm.benign ? (
          <>
            <div className="chat__recovery-title chat__recovery-title--paused">
              {vm.resourceWait && manualRecovery ? 'Recovery needed' : vm.label}
            </div>
            <div className="chat__recovery-copy">
              {vm.credits
                ? creditsCopy(block.pause?.provider)
                : vm.modelCapacityExhausted
                ? 'Five automatic retries were used. Choose another model, then Resume to continue your saved work.'
                : vm.settlementRecovery
                ? 'Your progress is saved. This Goal is unfinished. Resume to continue.'
                : vm.goalHandoff
                ? 'The agent stopped before arranging the next step. Your progress is saved. Resume to continue this Goal.'
                : block.pause?.kind === 'restart'
                ? block.resumable
                  ? block.pause.manual
                    ? 'Your work is saved. Resume to continue.'
                    : manualRecovery
                      ? 'This restart needs manual recovery. Your work is saved; Resume to continue.'
                    : 'Möbius will continue automatically when the restart is complete.'
                  : (block.message || 'This response is paused.')
                : vm.resourceWait
                  ? !manualRecovery
                    ? (block.message || 'Möbius will continue automatically when resources free up.')
                    : 'Automatic resource recovery is unavailable. Your work is saved; Resume to continue.'
                  : (block.message || 'Möbius will continue automatically.')}
            </div>
          </>
        ) : (
          <>
            {/* Header row: the "Error" label plus a one-tap copy of the raw
                message. Copying the full text from a button sidesteps native
                long-press selection, which is unreliable on phones and drops
                content once the message scrolls partly off-screen. */}
            <div className="chat__error-head">
              <span className="chat__error-label">{vm.label}</span>
              {block.message && <MessageCopyButton read={() => ({ plainText: block.message })} />}
            </div>
            <StandardMarkdown
              text={block.message || 'The agent ran into an issue.'}
            />
          </>
        )}
      </div>
      {/* The one time to watch, named once, with the policy that acts on it.
          Outside the status body: its toggle is interactive. */}
      {queued && (
        <RetryNextRow
          retryAt={pauseTiming(block.pause).checkAt}
          autoResumeControl={autoResumeControl}
        />
      )}
      {queued && autoResumeControl?.error && (
        <span className="chat__recovery-action-error" role="alert">{autoResumeControl.error}</span>
      )}
      {children}
      {/* A queued retry keeps its details last, under the actions. */}
      {queued && technicalDetails}
    </Notice>
  )
}
