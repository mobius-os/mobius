/** One next action for updating Möbius, with visible versions and a direct restart control. */
import { lazy, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { BASE } from '../../api/client.js'
import { repairChatHref } from '../../lib/errorRecovery.js'
import { platformUpdateStatusLabel, platformActivationLevel, platformPackageWarning, platformUpdateStall, reviewedUpdateUsesContainerRebuild } from '../../lib/platformUpdateState.js'
import { rebuildIsActive, rebuildAwaitingHostHelper, rebuildStatusLine } from '../../lib/containerRebuild.js'
import { containerVersionIdentity, platformVersionIdentity } from '../../lib/platformVersionIdentity.js'
import { formatUpstreamCommitDate } from '../../lib/platformProvenance.js'
import usePlatformUpdates from './usePlatformUpdates.js'
import useUpdateAgentChoice from './useUpdateAgentChoice.jsx'
import UpdateReviewModal from './UpdateReviewModal.jsx'
import UpdateRepairAction from './UpdateRepairAction.jsx'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'
import { platformUpdateRepairReason } from '../../lib/platformUpdateRepair.js'
import './PlatformUpdates.css'

const RESTART_CONFIRM_MIN_MS = 500
const UpdateChatPreview = lazy(() => import('./UpdateChatPreview.jsx'))

export default function PlatformUpdates({ active, refreshToken, onOpenChat, inertBoundaryRef, previewHostRef }) {
  const { chooseAgent, agentPicker } = useUpdateAgentChoice()
  const update = usePlatformUpdates({ active, refreshToken, chooseAgent })
  return <><PlatformUpdatesView update={update} active={active} onOpenChat={onOpenChat}
    inertBoundaryRef={inertBoundaryRef} previewHostRef={previewHostRef} />{agentPicker}</>
}

// Rendered with the real controller hook in Settings; an injected snapshot lets
// isolated tests exercise recovery presentation without mutating owner state.
export function PlatformUpdatesView({ update, active = true, onOpenChat, inertBoundaryRef, previewHostRef }) {
  const { platform, cachedPlatform, rebuild, version, phase, busy, refreshUpdateStatus } = update
  const [review, setReview] = useState(null)
  const [chatPreview, setChatPreview] = useState(null)
  const [confirmRestart, setConfirmRestart] = useState(null)
  const actionRef = useRef(null)
  const activeRef = useRef(active)
  activeRef.current = active
  const mountedRef = useRef(true)
  useLayoutEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const restoreFocus = useRef(false)
  const armedAt = useRef(0)
  const level = platformActivationLevel(platform)
  const restartNeeded = level === 'server_restart'
  const imageNeeded = reviewedUpdateUsesContainerRebuild(platform)
  const resolverId = update.boundResolverId || platform?.conflict_chat_id
  const rolledBack = platform?.state === 'rolled_back'
  // A prepared or installed update must finish (restart, or container
  // replacement) before another is offered.
  const unfinished = platform?.unfinished_update?.stage === 'finish' ? platform.unfinished_update : null
  // A new container is running the update and its replacement is not yet
  // confirmed; nothing else may start until it is.
  const settling = platform?.unfinished_update?.stage === 'settling'
  const preparedBehindLegacy = platform?.legacy_conflict && (unfinished || settling)
  const conflict = !preparedBehindLegacy && (platform?.state === 'conflict' || !!resolverId)
  const stall = platformUpdateStall(platform, rebuild)
  const packageWarning = platformPackageWarning(platform, rebuild)
  const available = platform?.available
  const pinnedRestart = unfinished?.action === 'restart'
  const restartEpisode = pinnedRestart ? unfinished.restart_episode : undefined
  const primaryRestartKey = `primary:${restartEpisode || ''}`
  const finishingWithRestart = pinnedRestart || (!unfinished && !available && !imageNeeded && restartNeeded)
  // A newer release waits behind the update in flight. Only a suggestion:
  // finishing this update stays the primary action.
  const newerBehind = platform?.newer_updates_available ? platform.unfinished_update : null
  const unavailable = !platform || platform.status_unavailable
  const activeRebuild = rebuildIsActive(rebuild)
  const recoveryRequired = rebuild?.state === 'needs_recovery'
  const versionPlatform = platform || cachedPlatform
  const mobiusVersion = platformVersionIdentity(versionPlatform, version)
  const containerVersion = containerVersionIdentity(version)
  const missingVersionLabel = versionPlatform ? 'Unavailable' : 'Checking…'
  const cardError = update.obsoleteReviewError ? '' : update.error
  const cardErrorCode = update.obsoleteReviewError ? '' : update.errorCode
  const repairReason = recoveryRequired
    ? 'The previous replacement still needs recovery in your deployment. Another update cannot start until it is resolved.'
    // A routine restart can belong to the previous release. Only an
    // unfinished update explicitly waiting for restart takes priority.
    : !conflict && !settling && (!pinnedRestart || update.restartRefused)
      && platformUpdateRepairReason({ platform, rebuild, error: cardError, errorCode: cardErrorCode })
  // A review is useful for identifying its chat, not for deciding what the
  // release needs now. With no current blocker, keep that chat secondary.
  const previousRepair = !repairReason && !conflict && !settling && onOpenChat
    && (!finishingWithRestart || update.repair?.kind === 'restart')
    && update.repair?.targetSha
    && !update.repair.unavailable ? update.repair : null

  useEffect(() => {
    if (!confirmRestart || busy) return
    const timeout = setTimeout(() => setConfirmRestart(null), 4000)
    return () => clearTimeout(timeout)
  }, [confirmRestart, busy])

  const closePreview = useCallback(() => {
    const opener = chatPreview?.opener.current
    if (!opener?.isConnected || opener.disabled) restoreFocus.current = true
    setChatPreview(null)
    refreshUpdateStatus?.()
  }, [chatPreview, refreshUpdateStatus])
  useEffect(() => {
    if (!active) {
      restoreFocus.current = false
      setChatPreview(null)
    }
  }, [active])

  useEffect(() => {
    if (!active || review || chatPreview || busy || !restoreFocus.current) return
    const frame = requestAnimationFrame(() => {
      if (!actionRef.current || actionRef.current.disabled) return
      restoreFocus.current = false
      actionRef.current.focus({ preventScroll: true })
    })
    return () => cancelAnimationFrame(frame)
  }, [active, review, chatPreview, busy, platform, confirmRestart])

  function openReview(intent = 'update') {
    if (chatPreview) closePreview()
    update.clearError()
    setConfirmRestart(null)
    setReview(intent)
  }
  function closeReview() { restoreFocus.current = true; setReview(null) }
  function openRepairPreview(chatId, opener = actionRef.current) {
    if (!chatId || !mountedRef.current) return
    setReview(null)
    if (!activeRef.current) return
    if (!previewHostRef) {
      onOpenChat?.(chatId)
      return
    }
    if (!previewHostRef.current) return
    setChatPreview({ id: chatId, opener: { current: opener } })
  }
  function openPreviewFromRepair(chatId) { openRepairPreview(chatId) }
  async function resolveInPreview(options) {
    const chatId = await update.resolve(options)
    openRepairPreview(chatId)
    return chatId
  }
  async function resumeInPreview(event) {
    const opener = event.currentTarget
    openRepairPreview(await update.resume(), opener)
  }
  function openFullChat(chatId) {
    restoreFocus.current = false
    onOpenChat(chatId)
  }
  // Drops the in-flight update, then reviews the latest release from scratch.
  async function retry() {
    if (await update.cancel(platform?.unfinished_update?.cancel_episode)) openReview()
  }
  async function check() {
    await update.check()
    restoreFocus.current = true
    // State from the check and focus restoration settle in the same render.
    actionRef.current?.focus({ preventScroll: true })
  }
  // The first press arms that button as its own confirmation; the second restarts.
  // A press right after arming is the same double-click, not a confirmation.
  function pressRestart(key, episode) {
    if (confirmRestart !== key) {
      armedAt.current = performance.now()
      return setConfirmRestart(key)
    }
    if (performance.now() - armedAt.current < RESTART_CONFIRM_MIN_MS) return
    setConfirmRestart(null)
    update.restart(episode)
  }

  const legacyRecovery = platform?.legacy_conflict && !resolverId && !preparedBehindLegacy
  const primary = conflict
    ? legacyRecovery && platform.clearable_legacy_episode && !update.resolverStatusUnverified
      ? { label: 'Clear old update record', act: () => update.clearLegacyConflict(platform.clearable_legacy_episode) }
      : update.resolverNeedsRecheck
      ? { label: 'Recheck status', act: update.recheckRepairStatus }
      : { label: update.resolverChatMissing ? 'Start a new chat'
      : resolverId ? 'Finish in chat' : 'Finish update', act: resolveInPreview }
    : settling
      ? { label: phase === 'checking' ? 'Checking…' : 'Check again', act: check }
    : finishingWithRestart
      ? pinnedRestart && !restartEpisode
        ? { label: 'Recheck status', act: check }
        : { label: confirmRestart === primaryRestartKey ? 'Confirm restart' : pinnedRestart ? 'Restart to finish' : 'Restart Möbius',
          act: () => pressRestart(primaryRestartKey, restartEpisode) }
    : unfinished
      ? { label: 'Finish update', act: () => openReview('finish') }
    : available
      ? { label: 'Review update', act: () => openReview() }
      : imageNeeded
        ? { label: 'Finish update', act: () => openReview('finish') }
        : { label: phase === 'checking' ? 'Checking…' : 'Check for updates', act: check }
  const status = recoveryRequired || activeRebuild ? rebuildStatusLine(rebuild)
    : settling ? 'Confirming the new container…'
    : update.reconnecting ? 'Restarting Möbius…'
      : !platform ? 'Checking update status…' : platformUpdateStatusLabel(platform)

  return (
    <section className="settings-group" aria-labelledby="platform-updates-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 id="platform-updates-title" className="settings-group__title">Updates</h2>
        </div>
      </div>
      <div className="settings-card platform-updates">
      <div className="platform-updates__heading">
        <p className="platform-updates__status" role="status">{status}</p>
      </div>
      <div className="platform-updates__actions">
        {repairReason ? (
          <UpdateRepairAction preview={update.repairPreview} platform={platform} rebuild={rebuild} error={cardError} errorCode={cardErrorCode} failure={update.failure}
            replacementRecovery={recoveryRequired ? rebuild : null}
            activationTarget={update.activationTarget}
            restartTarget={update.restartRefused && !recoveryRequired ? unfinished.target_sha : null}
            confirmedRepair={update.repair} unavailableChatId={update.unavailableChatId}
            beginRepairAdmission={update.beginRepairAdmission} pendingRepairs={update.pendingRepairs} recheckRepairStatus={update.recheckRepairStatus} repairAdmissionBlock={update.repairAdmissionBlock}
            onRepairReady={onOpenChat ? openPreviewFromRepair : undefined}
            disabled={busy} buttonRef={actionRef} className="settings__btn settings__btn--sm" />
        ) : (
          <button ref={actionRef} className={`settings__btn settings__btn--sm${!conflict && !available && !imageNeeded && !restartNeeded ? ' settings__btn--outline' : ''}`} disabled={busy || recoveryRequired || (conflict && !onOpenChat && !legacyRecovery)} onClick={primary.act}>
            {busy ? (phase === 'checking' ? 'Checking…' : phase === 'restarting' ? 'Restarting…' : phase === 'cancelling' ? 'Cancelling…' : 'Updating…') : primary.label}
          </button>
        )}
        {previousRepair && (
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline"
            disabled={busy} onClick={event => openRepairPreview(previousRepair.chatId, event.currentTarget)}>
            Open chat
          </button>
        )}
        {recoveryRequired && (
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline"
            disabled={busy} onClick={update.check}>
            {phase === 'checking' ? 'Checking recovery status…' : 'Check recovery status'}
          </button>
        )}
        {!recoveryRequired && repairReason && (rolledBack || cardError || cardErrorCode) && (
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline"
            disabled={busy} onClick={update.check}>
            {phase === 'checking' ? 'Checking…' : 'Check again'}
          </button>
        )}
        {platform?.unfinished_update?.cancellable && !busy && !recoveryRequired && (
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={() => update.cancel(platform.unfinished_update.cancel_episode)}>Cancel update</button>
        )}
      </div>
      {newerBehind && !stall && !repairReason && !busy && !recoveryRequired && (
        <div className="platform-updates__description">
          <p role="status">A version newer than the update in progress is available.{newerBehind.cancellable
            ? ' You can finish this one, or cancel it and update straight to the latest instead.'
            : ' It will be offered once this update finishes.'}</p>
          {newerBehind.cancellable && (
            <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={retry}>Cancel and update to latest</button>
          )}
        </div>
      )}
      {stall && !repairReason && !busy && (
        <div className="platform-updates__description">
          <p role="status">{stall.message}</p>
          {stall.canResume && !update.resolverNeedsRecheck && onOpenChat && (
            <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={update.resolverWriteNeedsRecheck ? update.recheckRepairStatus : resumeInPreview}>
              {update.resolverWriteNeedsRecheck ? 'Recheck status' : 'Resume'}
            </button>
          )}
          {stall.canRetry && (
            <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={retry}>Retry</button>
          )}
        </div>
      )}
      {legacyRecovery && !review && <p role="status" className="platform-updates__description">
        This older update did not record its target. {platform.clearable_legacy_episode
          ? 'Clear the old record to check for updates again. This leaves your installed code unchanged.'
          : 'Use your deployment’s recovery tools to inspect it before trying another update.'}
      </p>}
      {conflict && !legacyRecovery && update.resolverNeedsRecheck && !review && <p role="status" className="platform-updates__description">
        Möbius couldn’t verify which update still needs a resolver. Recheck before starting a chat.
      </p>}
      {packageWarning && !review && (
        <Alert color="warning" variant="soft" title={packageWarning.title} description={packageWarning.message} />
      )}
      {repairReason && !review && !update.reconnecting && (
        <div className="platform-updates__description">
          <p>{update.restartRefused && cardError && !recoveryRequired ? cardError : repairReason}</p>
          {(platform?.activation?.guidance || []).map(line => <p key={line}>{line}</p>)}
        </div>
      )}
      <div className="platform-updates__version-row">
        <dl className="platform-updates__versions">
          <dt>Code</dt><dd>{formatUpstreamCommitDate(versionPlatform?.contained_upstream_committed_at) || missingVersionLabel} {mobiusVersion.primarySha && <code>{mobiusVersion.primarySha}</code>}</dd>
          <dt>Container</dt><dd>{formatUpstreamCommitDate(versionPlatform?.current_build_committed_at || version?.build_date) || missingVersionLabel} {containerVersion.sha && <code>{containerVersion.sha}</code>}</dd>
        </dl>
        <button className="settings__btn settings__btn--outline settings__btn--sm" disabled={busy} onClick={() => pressRestart('dedicated')}>
          {phase === 'restarting' ? 'Restarting…' : confirmRestart === 'dedicated' ? 'Confirm restart' : 'Restart'}
        </button>
      </div>
      {(confirmRestart === 'dedicated' || (finishingWithRestart && confirmRestart === primaryRestartKey)) && <p className="platform-updates__description" role="status">Restarting briefly pauses active chats. This page will reconnect automatically. Confirm within 4 seconds, or let this prompt expire.</p>}
      {!busy && !conflict && !settling && !unfinished && !recoveryRequired && level === 'live' && platform?.image_build_applied === false && (
        <p className="platform-updates__description">{available && platform.update_contains_image_release
          ? 'The container is updated, but the code update is still required. Review the update to bring them together while keeping your local changes.'
          : !platform.served_sha
            ? 'The running code could not be identified, so it cannot be confirmed against this container.'
            : 'The running code does not include this container\'s own revision. Check for updates: if none is offered, the container was built outside the official releases (such as a fork or test build) and nothing needs doing.'}</p>
      )}
      {settling && !busy && !activeRebuild && !recoveryRequired && (
        <div className="platform-updates__description">
          <p>The new container is running this update. Möbius keeps the previous version ready until the replacement is confirmed; other updates wait until then.</p>
          {rebuild && rebuild.state !== 'succeeded' && (
            <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={update.keepSettling}>Keep this version</button>
          )}
        </div>
      )}
      {!busy && !unavailable && !conflict && !recoveryRequired && restartNeeded && !platform?.unfinished_update && (
        <p className="platform-updates__description">Your changes are ready. You can add more updates before restarting once.</p>
      )}
      {activeRebuild && rebuild.status_unavailable && (
        <p className="platform-updates__description">Reconnecting to Möbius. The update is still running.</p>
      )}
      {rebuildAwaitingHostHelper(rebuild) && !update.reconnecting && (
        <div className="platform-updates__description">
          <p role="status">{rebuild.message}</p>
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline"
            disabled={phase !== 'idle'} onClick={update.withdrawHostRequest}>
            {phase === 'cancelling' ? 'Withdrawing…' : 'Withdraw request'}
          </button>
        </div>
      )}
      {update.reconnecting && (
        <p className="platform-updates__description" role="status">{update.slow
          ? 'Taking longer than usual. Still checking; there is no need to restart again.'
          : 'The page will refresh when Möbius is ready.'}</p>
      )}
      {platform?.release_discovery_unavailable && (
        <p className="platform-updates__description" role="status">Couldn’t check for newer updates.</p>
      )}
      {update.checkResult && <p className="platform-updates__description" role="status">{update.checkResult}</p>}
      {!review && !repairReason && !update.obsoleteReviewError && update.error && <Alert color="danger" variant="soft" description={update.error} />}
      {review && (
        <UpdateReviewModal intent={review} platform={platform} rebuild={rebuild} onClose={closeReview}
          blockedByRecovery={recoveryRequired} canContinueReview={update.canContinueReview}
          restoreFocusRef={actionRef} inertBoundaryRef={inertBoundaryRef}
          onApply={plan => update.execute(plan, 'apply')}
          onRebuild={plan => update.execute(plan, 'rebuild')}
          onResolve={resolveInPreview} captureParkRequest={update.captureParkRequest} captureReviewStage={update.captureReviewStage} appliedResolverBlock={update.appliedResolverBlock} activationTarget={update.activationTarget} confirmedRepair={update.repair} unavailableChatId={update.unavailableChatId}
          beginRepairAdmission={update.beginRepairAdmission} pendingRepairs={update.pendingRepairs} recheckRepairStatus={update.recheckRepairStatus} repairAdmissionBlock={update.repairAdmissionBlock}
          onRepairReady={onOpenChat ? openPreviewFromRepair : undefined}
          onChooseAgent={update.chooseAgent} applying={phase === 'applying'} rebuilding={phase === 'rebuilding'}
          resolving={phase === 'resolving'} observing={update.reconnecting} applyError={update.error} applyErrorCode={update.errorCode} repairFailure={update.failure} onRefreshReview={update.clearError} applyProgress={update.progress} />
      )}
      </div>
      {active && chatPreview && <div className="settings__update-chat-preview">
        <LazySurface key={chatPreview.id} label="update-chat-preview" onDismiss={closePreview}>
          <UpdateChatPreview chatId={chatPreview.id} hostRef={previewHostRef}
            opener={chatPreview.opener} onOpenChat={openFullChat} onClose={closePreview}
            onUnavailable={update.forgetRepairChat} />
        </LazySurface>
        <a className="settings__update-chat-fallback" href={repairChatHref(chatPreview.id, BASE)}>Open chat</a>
      </div>}
    </section>
  )
}
