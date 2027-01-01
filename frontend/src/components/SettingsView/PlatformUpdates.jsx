/** One next action for updating Möbius, with visible versions and a direct restart control. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { DownloadCircle, Reload } from '@openai/apps-sdk-ui/components/Icon'
import { platformUpdateStatusLabel, platformActivationLevel, platformPackageWarning, platformUpdateStall, reviewedUpdateUsesContainerRebuild, platformAccountDisconnected, platformAccountDisconnectedNote } from '../../lib/platformUpdateState.js'
import { rebuildIsActive, rebuildAwaitingHostHelper, rebuildStatusLine } from '../../lib/containerRebuild.js'
import { containerVersionIdentity, platformVersionIdentity } from '../../lib/platformVersionIdentity.js'
import { formatUpstreamCommitDate } from '../../lib/platformProvenance.js'
import usePlatformUpdates from './usePlatformUpdates.js'
import useUpdateAgentChoice from './useUpdateAgentChoice.jsx'
import UpdateReviewModal from './UpdateReviewModal.jsx'
import { UpdateRepairFailedNote, useUpdateRepair } from './UpdateRepairAction.jsx'
import AutomaticUpdatesRows from './AutomaticUpdatesRows.jsx'
import VersionRows from './VersionRows.jsx'
import { ChatPreviewSurface } from '../Shell/AppChatPreview.jsx'
import { platformUpdateRepairReason } from '../../lib/platformUpdateRepair.js'
import { redactDiagnosticText } from '../../lib/diagnosticRedaction.js'
import { usePaneHost } from '../ui/PaneHost.jsx'
import useElapsedWhile from '../../hooks/useElapsedWhile.js'
import { elapsedLabel } from '../ChatView/toolTasks.js'
import './PlatformUpdates.css'

const RESTART_CONFIRM_MIN_MS = 500

// A version's date and commit, on one line that never breaks between the two.
function VersionLine({ label, version }) {
  return <span className="settings-item__sub settings-item__sub--wrap">{label} <span className="platform-updates__version">{version}</span></span>
}

// What a running Apply is doing, shown in the Updates row while the rest of
// Settings stays usable.
const UPDATE_PHASE_LABELS = {
  preparing: 'Preparing the update…', fetching: 'Getting the reviewed version…',
  reconciling: 'Combining the update with your local changes…',
  testing: 'Checking that your local changes still work on this version. This can take several minutes…',
  validating: 'Checking the update…', building: 'Getting everything ready…',
  finalizing: 'Finishing the update…',
}

function ApplyProgressLabel({ phase }) {
  const elapsed = useElapsedWhile(true)
  return <>{UPDATE_PHASE_LABELS[phase] || 'Preparing the update…'} {elapsedLabel(elapsed)}</>
}

export default function PlatformUpdates({ active, refreshToken, onOpenChat, onOpenAccount, inertBoundaryRef, sectionRef, attention = false }) {
  const { chooseAgent, agentPicker } = useUpdateAgentChoice()
  const update = usePlatformUpdates({ active, refreshToken, onOpenChat, chooseAgent })
  const automatic = <AutomaticUpdatesRows active={active} />
  // A check or an install can change what the instance follows or runs.
  const { platform } = update
  const versionKey = platform && [platform.checked_target_sha, platform.contained_upstream_sha,
    platform.release_channel?.channel, platform.release_channel?.version].join(':')
  const versionRows = <VersionRows active={active} refreshKey={versionKey} onChosen={update.refreshStatus} />
  return <><PlatformUpdatesView update={update} active={active} onOpenChat={onOpenChat} onOpenAccount={onOpenAccount}
    inertBoundaryRef={inertBoundaryRef} versionRows={versionRows} automatic={automatic}
    sectionRef={sectionRef} attention={attention} />{agentPicker}</>
}

// Rendered with the real controller hook in Settings; an injected snapshot lets
// isolated tests exercise recovery presentation without mutating owner state.
// The update's repair chat previews in the pane Settings renders in
// (PaneHost.jsx), or in `previewHostRef` when given; outside any pane, opening
// it navigates to the chat instead.
export function PlatformUpdatesView({ update, active = true, onOpenChat, onOpenAccount, inertBoundaryRef, previewHostRef: previewHostRefProp, versionRows = null, automatic = null, sectionRef, attention = false }) {
  const paneHostRef = usePaneHost()
  const previewHostRef = previewHostRefProp || paneHostRef
  const { platform, cachedPlatform, rebuild, version, phase, busy } = update
  const [review, setReview] = useState(null)
  const [previewChatId, setPreviewChatId] = useState(null)
  const [confirmRestart, setConfirmRestart] = useState(null)
  const actionRef = useRef(null)
  const statusRef = useRef(null)
  // Apply closes the review while the row's action is disabled for the run,
  // so focus goes to the row's status line instead of falling to the page.
  const focusStatusOnClose = useRef(false)
  const activeRef = useRef(active)
  activeRef.current = active
  const restoreFocus = useRef(false)
  const armedAt = useRef(0)
  const level = platformActivationLevel(platform)
  const restartNeeded = level === 'server_restart'
  const imageNeeded = reviewedUpdateUsesContainerRebuild(platform)
  const conflict = platform?.state === 'conflict'
  // A prepared or installed update must finish (restart, or container
  // replacement) before another is offered.
  const unfinished = platform?.unfinished_update?.stage === 'finish' ? platform.unfinished_update : null
  // A new container is running the update and its replacement is not yet
  // confirmed; nothing else may start until it is.
  const settling = platform?.unfinished_update?.stage === 'settling'
  const stall = platformUpdateStall(platform, rebuild)
  const packageWarning = platformPackageWarning(platform, rebuild)
  const available = platform?.available
  // A newer release waits behind the update in flight. Only a suggestion:
  // finishing this update stays the primary action.
  const newerBehind = platform?.newer_updates_available ? platform.unfinished_update : null
  const unavailable = !platform || platform.status_unavailable
  const accountDisconnected = platformAccountDisconnected(platform)
  const activeRebuild = rebuildIsActive(rebuild)
  const recoveryRequired = rebuild?.state === 'needs_recovery'
  const versionPlatform = platform || cachedPlatform
  const mobiusVersion = platformVersionIdentity(versionPlatform, version)
  const containerVersion = containerVersionIdentity(version)
  const missingVersionLabel = versionPlatform ? 'Unavailable' : 'Checking…'
  const codeLine = [formatUpstreamCommitDate(versionPlatform?.contained_upstream_committed_at) || missingVersionLabel, mobiusVersion.primarySha].filter(Boolean).join(' · ')
  const containerLine = [formatUpstreamCommitDate(versionPlatform?.current_build_committed_at || version?.build_date) || missingVersionLabel, containerVersion.sha].filter(Boolean).join(' · ')
  const repairReason = recoveryRequired
    ? 'The previous replacement still needs recovery in your deployment. Another update cannot start until it is resolved.'
    : !conflict && platformUpdateRepairReason({ platform, rebuild, error: update.error, errorCode: update.errorCode })
  // The repair's button sits with the row's actions; its failure note sits in
  // the row's notes panel, where it has the full width to wrap.
  const repair = useUpdateRepair({ platform, rebuild, error: update.error, errorCode: update.errorCode, enabled: !!repairReason, onRepairReady: onOpenChat ? showRepairChat : undefined })

  useEffect(() => {
    if (!confirmRestart || busy) return
    const timeout = setTimeout(() => setConfirmRestart(null), 4000)
    return () => clearTimeout(timeout)
  }, [confirmRestart, busy])

  const closePreview = useCallback(() => setPreviewChatId(null), [])
  useEffect(() => {
    if (!active) closePreview()
  }, [active, closePreview])

  useEffect(() => {
    if (review || !focusStatusOnClose.current) return
    focusStatusOnClose.current = false
    statusRef.current?.focus({ preventScroll: true })
  }, [review])

  useEffect(() => {
    if (review || busy || !restoreFocus.current) return
    const frame = requestAnimationFrame(() => {
      if (!actionRef.current || actionRef.current.disabled) return
      restoreFocus.current = false
      // Only reclaim focus that was lost (it fell to the page); never take it
      // from wherever the owner has since moved it, the status line included.
      const current = document.activeElement
      if (current && current !== document.body && current.isConnected) return
      actionRef.current.focus({ preventScroll: true })
    })
    return () => cancelAnimationFrame(frame)
  }, [review, busy, platform, confirmRestart])

  // The review covers the whole pane, the docked repair preview included, so
  // that preview closes rather than staying reachable by keyboard beneath it.
  function openReview(intent = 'update') {
    update.clearError()
    setConfirmRestart(null)
    setPreviewChatId(null)
    setReview(intent)
  }
  function closeReview() { restoreFocus.current = true; setReview(null) }
  function startReviewed(plan, kind) {
    focusStatusOnClose.current = true
    return update.execute(plan, kind)
  }
  function showRepairChat(chatId) {
    if (!chatId || !activeRef.current) return
    if (!previewHostRef?.current) {
      onOpenChat?.(chatId)
      return
    }
    setReview(null)
    setPreviewChatId(chatId)
  }
  async function resolveInPreview(agent) { showRepairChat(await update.resolve(agent)) }
  async function resumeInPreview() { showRepairChat(await update.resume()) }
  // Drops the in-flight update, then reviews the latest release from scratch.
  async function retry() {
    if (await update.cancel()) openReview()
  }
  async function check() {
    await update.check()
    restoreFocus.current = true
    // State from the check and focus restoration settle in the same render.
    actionRef.current?.focus({ preventScroll: true })
  }
  // The first press arms that button as its own confirmation; the second restarts.
  // A press right after arming is the same double-click, not a confirmation.
  function pressRestart(source) {
    update.clearError()
    if (confirmRestart !== source) {
      armedAt.current = performance.now()
      return setConfirmRestart(source)
    }
    if (performance.now() - armedAt.current < RESTART_CONFIRM_MIN_MS) return
    setConfirmRestart(null)
    update.restart()
  }

  const primary = conflict
    ? { label: platform?.conflict_chat_id ? 'Finish in chat' : 'Finish update', act: resolveInPreview }
    : settling
      ? { label: phase === 'checking' ? 'Checking…' : 'Check again', act: check }
    : unfinished?.action === 'restart'
      ? { label: confirmRestart === 'primary' ? 'Confirm restart' : 'Restart to finish', act: () => pressRestart('primary') }
    : unfinished
      ? { label: 'Finish update', act: () => openReview('finish') }
    : available
      ? { label: 'Review', name: 'Review update', act: () => openReview() }
      : imageNeeded
        ? { label: 'Finish update', act: () => openReview('finish') }
        : restartNeeded
          ? { label: confirmRestart === 'primary' ? 'Confirm restart' : 'Restart to finish', act: () => pressRestart('primary') }
          : { label: 'Check', name: 'Check for updates', act: check }
  const status = recoveryRequired || activeRebuild ? rebuildStatusLine(rebuild)
    : phase === 'applying' ? <ApplyProgressLabel phase={update.progress?.phase} />
    : phase === 'rebuilding' ? 'Starting the reviewed system update…'
    : settling ? 'Confirming the new container…'
    : update.reconnecting ? 'Restarting Möbius…'
      : !platform ? 'Checking update status…' : platformUpdateStatusLabel(platform)

  return (
    <section className={`settings-group${attention ? ' settings-setup-target' : ''}`} ref={sectionRef} tabIndex={-1}
      aria-labelledby="platform-updates-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 id="platform-updates-title" className="settings-group__title">Updates</h2>
        </div>
      </div>
      <div className="settings-list settings-list--compact platform-updates">
        <div className="settings-item settings-item--icon-row platform-updates__row">
          <span className={`settings-item__icon${available ? ' settings-item__icon--dot' : ''}`} aria-hidden="true"><DownloadCircle width={18} height={18} /></span>
          <span className="settings-item__body platform-updates__heading">
            <span ref={statusRef} tabIndex={-1} className="settings-item__title settings-item__title--wrap platform-updates__status" role="status">{status}</span>
            <VersionLine label="Code" version={codeLine} />
            <VersionLine label="Container" version={containerLine} />
          </span>
          <span className="settings-item__trail platform-updates__actions">
            {repairReason ? (
              <button ref={actionRef} type="button" className="settings__btn settings__btn--sm" disabled={busy || repair.repairActive} onClick={repair.start}>
                {repair.repairActive ? 'Opening chat…' : 'Ask Möbius'}
              </button>
            ) : (
              <button ref={actionRef} className={`settings__btn settings__btn--sm${!conflict && !available && !imageNeeded && !restartNeeded ? ' settings__btn--outline' : ''}`} disabled={busy || recoveryRequired || (conflict && !onOpenChat)} aria-label={busy ? undefined : primary.name} onClick={primary.act}>
                {busy ? (phase === 'checking' ? 'Checking…' : phase === 'restarting' ? 'Restarting…' : phase === 'cancelling' ? 'Cancelling…' : 'Updating…') : primary.label}
              </button>
            )}
            {recoveryRequired && (
              <button type="button" className="settings__btn settings__btn--sm settings__btn--outline"
                disabled={busy} onClick={update.check}>
                {phase === 'checking' ? 'Checking recovery status…' : 'Check recovery status'}
              </button>
            )}
            {platform?.unfinished_update?.cancellable && !busy && !recoveryRequired && (
              <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={update.cancel}>Cancel update</button>
            )}
          </span>
        </div>
        <div className="settings-item-panel platform-updates__notes">
          {repairReason && repair.failed && <UpdateRepairFailedNote />}
          {accountDisconnected && !busy && (
            <div className="platform-updates__description">
              <p role="status">{platformAccountDisconnectedNote(platform)}</p>
              {onOpenAccount && (
                <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={onOpenAccount}>Open account settings</button>
              )}
            </div>
          )}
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
              {stall.canResume && onOpenChat && (
                <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={resumeInPreview}>Resume</button>
              )}
              {stall.canRetry && (
                <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={retry}>Retry</button>
              )}
            </div>
          )}
          {packageWarning && !review && (
            <Alert color="warning" variant="soft" title={packageWarning.title} description={packageWarning.message} />
          )}
          {repairReason && !review && !update.reconnecting && (
            <div className="platform-updates__description">
              <p>{repairReason}</p>
              {(platform?.activation?.guidance || []).map(line => <p key={line}>{line}</p>)}
              {/* The review closes on Apply, so the row is the only place left
                  to read what the attempt reported behind the generic reason. */}
              {update.error && update.error !== repairReason && (
                <details className="platform-updates__failure">
                  <summary>Failure details</summary>
                  {/* Raw output can carry credentials; show it as the repair prompt sends it. */}
                  <p>{redactDiagnosticText(update.error)}</p>
                </details>
              )}
            </div>
          )}
          {confirmRestart === 'primary' && <p className="platform-updates__description" role="status">Restarting briefly pauses active chats. This page will reconnect automatically. Confirm within 4 seconds, or let this prompt expire.</p>}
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
          {update.checkResult && <p className="platform-updates__description" role="status">{update.checkResult}</p>}
          {!review && update.notice && <p className="platform-updates__description" role="status">{update.notice}</p>}
          {!review && !repairReason && update.error && <Alert color="danger" variant="soft" description={update.error} />}
        </div>
        {automatic}
        {versionRows}
        <div className="settings-item settings-item--icon-row">
          <span className="settings-item__icon" aria-hidden="true"><Reload width={18} height={18} /></span>
          <span className="settings-item__body">
            <span className="settings-item__title">Restart</span>
          </span>
          <span className="settings-item__trail">
            <button className="settings__btn settings__btn--outline settings__btn--sm" disabled={busy} onClick={() => pressRestart('dedicated')}>
              {phase === 'restarting' ? 'Restarting…' : confirmRestart === 'dedicated' ? 'Confirm restart' : 'Restart'}
            </button>
          </span>
        </div>
        <div className="settings-item-panel platform-updates__notes">
          {confirmRestart === 'dedicated' && <p className="platform-updates__description" role="status">Restarting briefly pauses active chats. This page will reconnect automatically. Confirm within 4 seconds, or let this prompt expire.</p>}
        </div>
      </div>
      {review && (
        <UpdateReviewModal intent={review} platform={platform} rebuild={rebuild} onClose={closeReview}
          restoreFocusRef={actionRef} inertBoundaryRef={inertBoundaryRef}
          onApply={plan => startReviewed(plan, 'apply')}
          onRebuild={plan => startReviewed(plan, 'rebuild')}
          onResolve={resolveInPreview} onRepairReady={onOpenChat ? showRepairChat : undefined}
          onChooseAgent={update.chooseAgent} resolving={phase === 'resolving'}
          applyError={update.error} applyErrorCode={update.errorCode} onRefreshReview={update.clearError} />
      )}
      {active && previewChatId && <ChatPreviewSurface key={previewChatId} label="update-repair-preview"
        chatId={previewChatId} hostRef={previewHostRef} opener={actionRef} fallbackTitle="Finishing the update"
        onOpenChat={onOpenChat} onClose={closePreview} />}
      {repair.agentPicker}
    </section>
  )
}
