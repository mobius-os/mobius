/** Reviews one immutable update or unfinished activation before the owner commits to it. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import useElapsedWhile from '../../hooks/useElapsedWhile.js'
import { elapsedLabel } from '../ChatView/toolTasks.js'
import { retiredLocalCopies, shortSha, summarizePreview } from '../../lib/platformUpdatePreview.js'
import { deploymentKindLabel, platformActivationLabel, reviewedUpdateUsesContainerRebuild } from '../../lib/platformUpdateState.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'
import UpdateRepairAction from './UpdateRepairAction.jsx'
import { platformUpdateRepairReason } from '../../lib/platformUpdateRepair.js'
import './UpdateReviewModal.css'

const UPDATE_PHASE_LABELS = {
  preparing: 'Preparing the update…', fetching: 'Getting the reviewed version…',
  reconciling: 'Combining the update with your local changes…',
  testing: 'Checking that your local changes still work on this version. This can take several minutes…',
  validating: 'Checking the update…', building: 'Getting everything ready…',
  finalizing: 'Finishing the update…',
}

function localImagePathLabel(path) {
  if (path === 'Dockerfile') return 'Tools and versions included with Möbius'
  if (path.startsWith('backend/scripts/seed-skills/')) return 'Built-in skill template — not the installed skill'
  if (['backend/requirements.txt', 'backend/requirements.lock'].includes(path)) {
    return 'Python packages included with Möbius'
  }
  if (path.startsWith('backend/runtime/')) return 'Protected startup files'
  if (path.includes('entrypoint')) return 'Startup behavior'
  return 'System setup'
}

export function RetiredLocalCopies({ copies }) {
  if (!copies.length) return null
  return (
    <section className="urm__retired">
      <h3>Local copies that will be replaced</h3>
      <p>These changes were merged into Möbius, so the update uses the released version. Your old copies stay in the server’s history, so they can be recovered.</p>
      <ul>{copies.map(copy => <li key={copy.path}>
        <code>{copy.path}</code> · from <a href={copy.url} target="_blank" rel="noopener noreferrer">#{copy.pr}</a>
      </li>)}</ul>
    </section>
  )
}

export default function UpdateReviewModal({
  intent = 'update', platform, rebuild, onClose, onApply, onRebuild, onResolve, onChooseAgent,
  blockedByRecovery = false, canContinueReview,
  applying, rebuilding, resolving, observing, applyError, applyErrorCode, repairFailure, onRefreshReview, applyProgress,
  restoreFocusRef, inertBoundaryRef, activationTarget, confirmedRepair, unavailableChatId, beginRepairAdmission, pendingRepairs, recheckRepairStatus, repairAdmissionBlock, appliedResolverBlock, captureParkRequest, captureReviewStage, onRepairReady,
}) {
  const [preview, setPreview] = useState(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [reviewSuperseded, setReviewSuperseded] = useState(false)
  const reviewedTarget = useRef(null)
  const previewRead = useRef(0)
  const [resultState, setResultState] = useState('')
  const [appliedResolver, setAppliedResolver] = useState(null)
  const [parking, setParking] = useState(false)
  const parkingRef = useRef(false)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const resultActionRef = useRef(null)
  const applyAttemptedRef = useRef(false)
  const inFlight = applying || rebuilding || resolving || parking
  const busy = inFlight || observing
  const applyElapsed = useElapsedWhile(applying)

  const loadPreview = useCallback(async () => {
    const read = ++previewRead.current
    const current = () => read === previewRead.current && mountedRef.current
    const selectedRepairStage = captureReviewStage?.()
    setLoading(true); setLoadError(''); setPreview(null); onRefreshReview?.()
    try {
      const response = await api.platform.updatePreview({ intent })
      const body = await response.json().catch(() => null)
      if (!response.ok) {
        const detail = body?.detail
        throw new Error(detail?.message || (typeof detail === 'string' && detail) || 'Couldn’t verify this update.')
      }
      if (typeof body?.actionable !== 'boolean' || !Array.isArray(body?.activation?.required_actions)) {
        throw new Error('The server has not loaded these update controls yet. Close this review and use Restart server in Settings.')
      }
      if (!current()) return
      // Refreshing can update evidence for the same release, not substitute a
      // newer one beneath this dialog's existing result or confirmation.
      if (reviewedTarget.current && body.target_sha !== reviewedTarget.current) {
        setReviewSuperseded(true)
        return
      }
      reviewedTarget.current = body.target_sha || null
      setPreview({ ...body, selectedRepairStage })
    } catch (error) {
      if (current()) setLoadError(error.message || 'Couldn’t verify this update.')
    } finally {
      if (current()) setLoading(false)
    }
  }, [intent, onRefreshReview, captureReviewStage])
  useEffect(() => { loadPreview() }, [loadPreview])

  const requestClose = useCallback(() => { if (!inFlight) onClose() }, [inFlight, onClose])
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: closeRef, restoreFocusRef,
    onClose: requestClose, closeOnEscape: !inFlight, modal: false, lockScroll: false,
    inertBoundaryRef })

  // Blockers and overlaps are resolved on a frozen copy of the merged update,
  // never on the live checkout: park the update, then open its resolver chat.
  const [fixError, setFixError] = useState('')
  const [parkNeedsRecheck, setParkNeedsRecheck] = useState(false)
  async function handleFixWithAgent() {
    // A ref closes the same-tick double-click gap before React paints disabled.
    if (parkingRef.current || busy || blockedByRecovery || !preview?.plan_id) return
    parkingRef.current = true
    setFixError('')
    try {
      const park = captureParkRequest(preview)
      const agent = await onChooseAgent()
      if (!agent || !mountedRef.current) return
      setParking(true)
      const { parked, parkRequest } = await park()
      if (mountedRef.current) {
        const chatId = await onResolve({ selectedAgent: agent, parked, parkRequest })
        if (!chatId && mountedRef.current) {
          setParkNeedsRecheck(true)
          setFixError('Möbius didn’t open a resolver for this update. Recheck status or return to Updates for the current action.')
        }
      }
    } catch (error) {
      if (mountedRef.current) {
        if (error.code === 'update_plan_stale' || error.code === 'finish_update_first') setParkNeedsRecheck(true)
        setFixError(error instanceof TypeError
          ? 'Couldn’t reach Möbius. Check the update status before trying again.'
          : error.message || 'Couldn’t confirm whether this update was prepared. Check its status before trying again.')
      }
    } finally {
      parkingRef.current = false
      if (mountedRef.current) setParking(false)
    }
  }

  async function handleApply() {
    if (blockedByRecovery || canContinueReview?.() === false) return
    applyAttemptedRef.current = true
    const plan = { plan_id: preview.plan_id, current_sha: preview.current_sha,
      target_sha: preview.target_sha, image_digest: preview.image_digest, preview }
    const result = await (reviewedUpdateUsesContainerRebuild(preview) ? onRebuild(plan) : onApply(plan))
    if (result?.state === 'conflict' || result?.state === 'rolled_back') {
      setAppliedResolver(result.resolver || null)
      setResultState(result.state)
    }
    // The request owner returns ok only for an explicit accepted domain outcome.
    // HTTP success alone never closes this review.
    else if (result?.ok) onClose()
  }
  const summary = summarizePreview(preview)
  const target = shortSha(preview?.target_sha)
  const commits = preview?.commits || []
  const files = preview?.files || []
  const activation = preview?.activation
  const rebuildUpdate = reviewedUpdateUsesContainerRebuild(preview)
  const finish = preview?.operation === 'finish' || intent === 'finish'
  const hasResult = ['conflict', 'rolled_back'].includes(resultState)
  const resolverBlock = resultState === 'conflict' && appliedResolverBlock?.(appliedResolver)
  const hasPlan = !!(preview?.plan_id && preview?.current_sha && preview?.target_sha)
  const actionable = preview?.actionable
  const localImagePaths = preview?.local_image_paths || []
  const retiredCopies = retiredLocalCopies(preview)
  // Predicted with the same merge Apply runs: an agent merges these instead
  // of Apply stopping on them.
  const overlaps = !finish && preview?.conflict_paths?.length > 0
  const needsAgent = overlaps
  // The review proved there is nothing to apply. A leftover rolled_back flag
  // must not turn this into a "needs repair" offer — that is the contradictory
  // "already complete + agent repair" state. Show a single Done instead.
  const nothingToApply = !!preview && actionable === false && !hasResult
  const phaseLabel = (applyProgress?.plan_id === preview?.plan_id && UPDATE_PHASE_LABELS[applyProgress?.phase]) || 'Preparing the update…'
  const progressLabel = observing ? 'Confirming the request. No second update will be sent…' : rebuilding ? 'Starting the reviewed system update…'
    : `${phaseLabel} ${elapsedLabel(applyElapsed)}`
  const needsRestart = activation?.level === 'server_restart'
  const hasVerifiedReview = !!preview && !loading && !loadError && !reviewSuperseded
  const repairReason = hasVerifiedReview && (
    (resultState === 'conflict' || nothingToApply) ? null : platformUpdateRepairReason({
      preview, platform: { ...platform, state: resultState || platform?.state }, error: applyError, errorCode: applyErrorCode,
    })
  )
  useEffect(() => {
    // Result and repair actions can be rendered while the request owner is
    // still settling its phase. Wait for the action to become enabled before
    // moving focus; otherwise focusing a disabled button is a no-op and the
    // pane loses its recovery affordance.
    if (!busy && (reviewSuperseded || (applyAttemptedRef.current && (resultState || repairReason)))) {
      resultActionRef.current?.focus({ preventScroll: true })
    }
  }, [busy, repairReason, resultState, reviewSuperseded])

  return (
    <div className="urm__overlay" role="presentation" onClick={requestClose}>
      <div ref={dialogRef} className="urm" role="dialog" aria-modal="false" aria-labelledby="urm-title"
        tabIndex={-1} onClick={event => event.stopPropagation()}>
        <div className="urm__head">
          <h2 id="urm-title" className="urm__title">{reviewSuperseded ? 'Review changed' : hasResult
            ? (resultState === 'conflict' ? 'Update not applied' : 'Update rolled back')
            : finish ? 'Finish update' : 'Review update'}</h2>
          <button ref={closeRef} type="button" className="urm__close" onClick={requestClose} aria-label="Close" disabled={inFlight}>
            <X width={20} height={20} />
          </button>
        </div>
        <div className="urm__body">
          {reviewSuperseded ? (
            <p className="urm__notice" role="status">A different release is now available. Return to Updates to review it separately.</p>
          ) : blockedByRecovery ? (
            <p className="urm__notice" role="status">A previous container replacement needs recovery. Return to Updates and choose Ask Möbius there before continuing with this review.</p>
          ) : hasResult ? (
            <div className="urm__notice" role="status">
              <strong>{resultState === 'conflict' ? 'Your current version is still running.' : 'Your earlier source was restored.'}</strong>
              <p>{resultState === 'conflict'
                ? 'Your local changes overlap this update. Resolve the overlap in chat when you’re ready.'
                : 'The update did not pass its checks. Your chats, apps, and saved changes are still there. Review the details before trying again.'}</p>
            </div>
          ) : loading ? <p className="urm__notice" role="status">Checking this update…</p>
            : loadError ? <p className="urm__notice" role="status">{loadError}</p>
              : !actionable ? <p className="urm__notice" role="status">There’s nothing to apply. This update is already complete.</p>
                : <>
                  <section className="urm__overview">
                    <h3>{repairReason ? 'This update needs help' : finish ? 'Make the installed update active' : 'Update Möbius'}</h3>
                    <p>{overlaps
                      ? 'Some of your local changes overlap this update.'
                      : repairReason || (finish ? 'Finish setting up the installed update.'
                      : `Install this reviewed update while keeping your changes${retiredCopies.length ? ', except local copies this release already includes (listed below)' : ''}. If anything overlaps, Möbius pauses and asks you to resolve it.`)}</p>
                    <h3>What to expect</h3>
                    <p>{overlaps
                      ? 'Möbius will keep running as it is. An agent merges the overlapping files on a separate copy, checks the result, and finishes the update.'
                      : repairReason
                      ? 'Open a chat with the update details included. Möbius will check what’s needed and help finish the update, asking before any restart.'
                      : rebuildUpdate
                      ? 'Möbius will briefly go offline while the updated system starts. Active chats pause and resume when ready, and this page reconnects automatically.'
                      : needsRestart
                        ? 'The update is prepared now. A separate restart makes it active, so you can keep working and combine more updates first.'
                        : 'The interface is rebuilt or changes take effect when next used. No server restart is needed.'}</p>
                    {localImagePaths.length > 0 && !repairReason && <p>Your changes to how Möbius itself runs stay saved, but the official system doesn’t run them. Afterwards, ask Möbius to set up anything you still need another way.</p>}
                    {rebuildUpdate && !repairReason && <p>If the updated system does not pass its checks, Möbius tries to restore the previous system image. Your chats, apps, data, and newly installed source stay in place, so that combination may still need attention.</p>}
                  </section>
                  <RetiredLocalCopies copies={retiredCopies} />
                  <details className="urm__technical">
                    <summary>Technical details{summary.fileCount ? ` · ${summary.fileCount} files` : ''}</summary>
                    <p>Reviewed version <code className="urm__sha">{target}</code> · {activation && deploymentKindLabel(activation)}</p>
                    {activation && <p>{platformActivationLabel(activation)}</p>}
                    {localImagePaths.length > 0 && <>
                      <h3>Local system changes that won’t run</h3>
                      <p>These files keep your changes, but the official system for this update is built without them.</p>
                      <ul>{localImagePaths.map(path => <li key={path}><strong>{localImagePathLabel(path)}</strong><br /><code>{path}</code></li>)}</ul>
                    </>}
                    {overlaps && <>
                      <h3>Local changes that overlap</h3>
                      <ul>{preview.conflict_paths.map(path => <li key={path}><code>{path}</code></li>)}</ul>
                    </>}
                    {(activation?.guidance || []).map(line => <p key={line}>{line}</p>)}
                    {(activation?.reasons || []).length > 0 && <ul>{activation.reasons.map(reason => <li key={reason.code}>{reason.summary}</li>)}</ul>}
                    {commits.length > 0 && <section>
                      <h3>{summary.commitCount} commits</h3>
                      {summary.commitsTruncated && <p>Showing the newest {commits.length}.</p>}
                      <ul className="urm__commits">{commits.map(commit => <li key={commit.sha}>
                        <code className="urm__sha">{shortSha(commit.sha)}</code> {commit.subject}
                      </li>)}</ul>
                    </section>}
                    {files.length > 0 && <UnifiedDiff diff={preview?.diff} summaryOverrides={files} diffTruncated={!!preview?.diff_truncated} />}
                  </details>
                </>}
          {busy && <p className="urm__notice" role="status">{parking ? 'Preparing the reviewed update for an agent…' : progressLabel}</p>}
        </div>
        {(resolverBlock === 'changed' || resolverBlock === 'missing') && <p role="status" className="urm__notice">
          {resolverBlock === 'missing'
            ? 'The response did not identify this review’s conflict. Go back to Updates to see what the server confirmed.'
            : 'This review can’t verify its original conflict. Recheck status or close the review to see the current update in Settings.'}
        </p>}
        {fixError && <div className="urm__error"><Alert color="danger" variant="soft" description={fixError} /></div>}
        {applyError && <div className="urm__error">{repairReason
          ? <details><summary>Failure details</summary><p>{applyError}</p></details>
          : <Alert color="danger" variant="soft" description={applyError} />}</div>}
        <div className="urm__foot">
          {reviewSuperseded || blockedByRecovery ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm" onClick={requestClose} disabled={inFlight}>Back to Updates</button> : <>
          {parkNeedsRecheck ? <button type="button" className="settings__btn settings__btn--sm settings__btn--outline"
            onClick={recheckRepairStatus} disabled={inFlight}>Recheck status</button> : <>
            {!nothingToApply && <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={requestClose} disabled={inFlight}>{observing ? 'Keep working' : 'Not now'}</button>}
          </>}
          {nothingToApply ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm" onClick={requestClose} disabled={busy}>Done</button>
          : parkNeedsRecheck ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm"
            onClick={requestClose} disabled={busy}>Back to Updates</button>
          : needsAgent && hasPlan ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm"
            onClick={handleFixWithAgent} disabled={busy || loading}>{parking ? 'Preparing…' : resolving ? 'Opening chat…' : 'Fix with an agent'}</button>
          : repairReason ? <>
            <UpdateRepairAction preview={preview} selectedRepairStage={applyAttemptedRef.current ? undefined : preview.selectedRepairStage} observedPlatform={platform} platform={{ ...platform, state: resultState || platform?.state }} rebuild={rebuild} error={applyError} errorCode={applyErrorCode} failure={repairFailure} disabled={busy || loading} buttonRef={resultActionRef} activationTarget={activationTarget} confirmedRepair={confirmedRepair} unavailableChatId={unavailableChatId} beginRepairAdmission={beginRepairAdmission} pendingRepairs={pendingRepairs} recheckRepairStatus={recheckRepairStatus} repairAdmissionBlock={repairAdmissionBlock} onRefreshPlan={loadPreview} onRepairReady={onRepairReady} className="settings__btn settings__btn--sm" label="Fix with an agent" />
          </>
          : resolverBlock === 'missing' ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm"
            onClick={requestClose} disabled={busy}>Back to Updates</button>
          : resolverBlock ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm"
            onClick={recheckRepairStatus} disabled={busy}>Recheck status</button>
          : hasResult ? <button ref={resultActionRef} type="button" className="settings__btn settings__btn--sm"
            onClick={resultState === 'conflict' ? () => onResolve({ expectedResolver: appliedResolver }) : requestClose} disabled={busy}>
            {resultState === 'conflict' ? (resolving ? 'Opening…' : 'Resolve in chat') : 'Done'}
          </button> : (loadError || ['update_plan_stale', 'update_plan_invalid', 'activation_changed'].includes(applyErrorCode)) ? <button type="button" className="settings__btn settings__btn--sm" onClick={loadPreview} disabled={busy}>{loadError ? 'Try again' : 'Refresh review'}</button>
            : <button type="button" className="settings__btn settings__btn--sm" onClick={handleApply} disabled={busy || loading || !actionable || !hasPlan}>
              {busy ? 'Updating…' : rebuildUpdate ? 'Update now' : 'Apply update'}
            </button>}
          </>}
        </div>
      </div>
    </div>
  )
}
