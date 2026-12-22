/** Reviews one immutable update or unfinished activation before the owner commits to it. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { retiredLocalCopies, shortSha, summarizePreview } from '../../lib/platformUpdatePreview.js'
import { deploymentKindLabel, platformActivationLabel, reviewedUpdateUsesContainerRebuild } from '../../lib/platformUpdateState.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'
import UpdateRepairAction from './UpdateRepairAction.jsx'
import { platformUpdateRepairReason } from '../../lib/platformUpdateRepair.js'
import './UpdateReviewModal.css'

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
  resolving, applyError, applyErrorCode, onRefreshReview,
  restoreFocusRef, inertBoundaryRef, onRepairReady,
}) {
  const [preview, setPreview] = useState(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [parking, setParking] = useState(false)
  const parkingRef = useRef(false)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  // Apply hands the update to the Settings row and closes this review, so
  // only the agent hand-off can be in flight while it is open.
  const inFlight = resolving || parking
  const busy = inFlight

  const loadPreview = useCallback(async () => {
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
      setPreview(body)
    } catch (error) { setLoadError(error.message || 'Couldn’t verify this update.') }
    finally { setLoading(false) }
  }, [intent, onRefreshReview])
  useEffect(() => { loadPreview() }, [loadPreview])

  const requestClose = useCallback(() => { if (!inFlight) onClose() }, [inFlight, onClose])
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: closeRef, restoreFocusRef,
    onClose: requestClose, closeOnEscape: !inFlight, modal: false, lockScroll: false,
    inertBoundaryRef })

  // Blockers and overlaps are resolved on a frozen copy of the merged update,
  // never on the live checkout: park the update, then open its resolver chat.
  const [fixError, setFixError] = useState('')
  async function handleFixWithAgent() {
    // A ref closes the same-tick double-click gap before React paints disabled.
    if (parkingRef.current || busy || !preview?.plan_id) return
    parkingRef.current = true
    setFixError('')
    try {
      const agent = await onChooseAgent()
      if (!agent || !mountedRef.current) return
      setParking(true)
      const response = await api.platform.parkForAgent({ plan_id: preview.plan_id,
        current_sha: preview.current_sha, target_sha: preview.target_sha, image_digest: preview.image_digest })
      if (!response.ok) {
        const body = await response.json().catch(() => null)
        const detail = body?.detail
        throw new Error(detail?.message || (typeof detail === 'string' && detail)
          || 'Couldn’t prepare this update for an agent. Check its status before trying again.')
      }
      if (mountedRef.current) {
        const resolution = onResolve(agent)
        setParking(false)
        await resolution
      }
    } catch (error) {
      if (mountedRef.current) setFixError(error instanceof TypeError
        ? 'Couldn’t reach Möbius. Check the update status before trying again.'
        : error.message || 'Couldn’t confirm whether this update was prepared. Check its status before trying again.')
    } finally {
      parkingRef.current = false
      if (mountedRef.current) setParking(false)
    }
  }

  // The update runs from Settings' Updates row, which shows its progress and
  // outcome (overlap, rollback, errors) and keeps the rest of Settings usable.
  // The review only starts it; it never holds the pane while it runs.
  function handleApply() {
    const plan = { plan_id: preview.plan_id, current_sha: preview.current_sha,
      target_sha: preview.target_sha, image_digest: preview.image_digest }
    void (reviewedUpdateUsesContainerRebuild(preview) ? onRebuild(plan) : onApply(plan))
    onClose()
  }
  // A large update's combined diff is cut short; each remaining file loads its
  // own diff from the same reviewed revisions when opened.
  const diffBase = preview?.diff_base
  const reviewedTarget = preview?.target_sha
  const loadFileDiff = useCallback(async path => {
    const response = await api.platform.updateFileDiff({ base: diffBase, target: reviewedTarget, path })
    if (!response.ok) throw new Error('file diff unavailable')
    return response.json()
  }, [diffBase, reviewedTarget])
  const summary = summarizePreview(preview)
  const target = shortSha(preview?.target_sha)
  const commits = preview?.commits || []
  const files = preview?.files || []
  const activation = preview?.activation
  const rebuildUpdate = reviewedUpdateUsesContainerRebuild(preview)
  const finish = preview?.operation === 'finish' || intent === 'finish'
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
  const nothingToApply = !!preview && actionable === false
  const needsRestart = activation?.level === 'server_restart'
  const repairReason = nothingToApply ? null : platformUpdateRepairReason({
    preview, platform, error: applyError, errorCode: applyErrorCode,
  })

  return (
    <div className="urm__overlay" role="presentation" onClick={requestClose}>
      <div ref={dialogRef} className="urm" role="dialog" aria-modal="false" aria-labelledby="urm-title"
        tabIndex={-1} onClick={event => event.stopPropagation()}>
        <div className="urm__head">
          <h2 id="urm-title" className="urm__title">{finish ? 'Finish update' : 'Review update'}</h2>
          <button ref={closeRef} type="button" className="urm__close" onClick={requestClose} aria-label="Close" disabled={inFlight}>
            <X width={20} height={20} />
          </button>
        </div>
        <div className="urm__body">
          {loading ? <p className="urm__notice" role="status">Checking this update…</p>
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
                    {files.length > 0 && <UnifiedDiff diff={preview?.diff} summaryOverrides={files} diffTruncated={!!preview?.diff_truncated}
                      loadFileDiff={diffBase && reviewedTarget ? loadFileDiff : null} />}
                  </details>
                </>}
          {parking && <p className="urm__notice" role="status">Preparing the reviewed update for an agent…</p>}
        </div>
        {fixError && <div className="urm__error"><Alert color="danger" variant="soft" description={fixError} /></div>}
        {applyError && <div className="urm__error">{repairReason
          ? <details><summary>Failure details</summary><p>{applyError}</p></details>
          : <Alert color="danger" variant="soft" description={applyError} />}</div>}
        <div className="urm__foot">
          {!nothingToApply && <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={requestClose} disabled={inFlight}>Not now</button>}
          {nothingToApply ? <button type="button" className="settings__btn settings__btn--sm" onClick={requestClose} disabled={busy}>Done</button>
          : needsAgent && hasPlan ? <button type="button" className="settings__btn settings__btn--sm"
            onClick={handleFixWithAgent} disabled={busy || loading}>{parking ? 'Preparing…' : resolving ? 'Opening chat…' : 'Fix with an agent'}</button>
          : repairReason ? <>
            <UpdateRepairAction preview={preview} platform={platform} rebuild={rebuild} error={applyError} errorCode={applyErrorCode} disabled={busy || loading} onRepairReady={onRepairReady} className="settings__btn settings__btn--sm" label="Fix with an agent" />
          </>
          : (loadError || ['update_plan_stale', 'update_plan_invalid', 'activation_changed'].includes(applyErrorCode)) ? <button type="button" className="settings__btn settings__btn--sm" onClick={loadPreview} disabled={busy}>{loadError ? 'Try again' : 'Refresh review'}</button>
            : <button type="button" className="settings__btn settings__btn--sm" onClick={handleApply} disabled={busy || loading || !actionable || !hasPlan}>
              {rebuildUpdate ? 'Update now' : 'Apply update'}
            </button>}
        </div>
      </div>
    </div>
  )
}
