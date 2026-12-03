/** Update-specific evidence uses the shared retry-safe agent repair lifecycle. */
import useAgentRepair from '../../hooks/useAgentRepair.js'
import { errorRecoveryFingerprint } from '../../lib/errorRecovery.js'
import useUpdateAgentChoice from './useUpdateAgentChoice.jsx'
import { replacementRepairIdentity, updateRepairStage } from './usePlatformUpdates.js'
import { buildPlatformUpdateRepairPrompt, platformUpdateRepairEvidence, platformUpdateRepairFingerprint } from '../../lib/platformUpdateRepair.js'
import { reviewedUpdateUsesContainerRebuild } from '../../lib/platformUpdateState.js'

export default function UpdateRepairAction({ preview, platform, observedPlatform = platform, selectedRepairStage, rebuild, error, errorCode, failure, restartTarget, activationTarget, replacementRecovery, disabled, buttonRef, confirmedRepair, unavailableChatId, beginRepairAdmission, pendingRepairs, recheckRepairStatus, repairAdmissionBlock, onRefreshPlan, onRepairReady, className = 'settings__btn settings__btn--sm', label = 'Ask Möbius' }) {
  const { chooseAgent, agentPicker } = useUpdateAgentChoice()
  // Recovery belongs to the blocked replacement, not to an unrelated Apply
  // review. Use the same evidence for the prompt, fingerprint and chat link.
  const recovery = !!replacementRecovery
  const reviewOnly = selectedRepairStage !== undefined
  // A failed maintenance restart never selects a release. Update status is
  // diagnostic context, not permission inherited by that separate action.
  const maintenance = !recovery && !reviewOnly && failure?.kind === 'maintenance-restart'
  const review = recovery || maintenance ? null : preview
  const evidence = platformUpdateRepairEvidence(recovery
    ? { rebuild: replacementRecovery } : { preview: review, platform, rebuild, error, errorCode })
  // The server identifies a source rollback by the failed release. Local
  // request errors, the selected release and restart readiness can all change
  // while that same rollback still needs attention.
  const rollbackTarget = platform?.state === 'rolled_back' && !recovery && !maintenance
    && (!review?.target_sha || review.target_sha === platform.rollback_target_sha)
    ? platform.rollback_target_sha : null
  const installedBlocker = !recovery && !maintenance && !rollbackTarget && !restartTarget
    && (!review || (review.operation === 'finish' && review.target_sha === activationTarget))
    ? activationTarget : null
  const replacement = !maintenance && !rollbackTarget && !installedBlocker && !restartTarget
    ? replacementRepairIdentity(evidence.replacement) : null
  const restartEpisode = restartTarget ? platform?.unfinished_update?.restart_episode : null
  const legacyFingerprint = platformUpdateRepairFingerprint(evidence)
  const fingerprint = maintenance
    ? errorRecoveryFingerprint('platform-restart-diagnosis', JSON.stringify([evidence.installed_release, error]))
    : restartEpisode ? errorRecoveryFingerprint('platform-update-restart', restartEpisode)
    : rollbackTarget
    ? errorRecoveryFingerprint('platform-update', JSON.stringify({ rollbackTarget }))
    : installedBlocker ? errorRecoveryFingerprint('platform-update', JSON.stringify({
      installedBlocker, actions: [...platform.activation.required_actions].sort(),
    })) : legacyFingerprint
  const operation = maintenance ? 'restart-diagnosis' : rollbackTarget ? 'rollback'
    : replacement ? 'replacement' : installedBlocker ? 'activation' : restartTarget ? 'finish' : review?.operation
  const targetSha = maintenance ? null
    : rollbackTarget || installedBlocker || replacement?.targetSha || review?.target_sha || restartTarget
  const context = {
    stage: reviewOnly ? selectedRepairStage : updateRepairStage(observedPlatform),
    reviewOnly,
    // A transient error is only the blocker when there is no independently
    // actionable rollback, activation requirement, or replacement failure.
    failure: !rollbackTarget && !installedBlocker && !replacement && (error || errorCode) ? failure : null,
    preview: review, replacementRecovery, replacement, targetSha, operation, restartEpisode,
    kind: maintenance || restartTarget ? 'restart'
      : !rollbackTarget && !installedBlocker && (reviewedUpdateUsesContainerRebuild(review) || replacement) ? 'rebuild' : 'apply',
  }
  // The old fingerprint did not encode a bare rollback_target_sha. Reuse
  // a pre-upgrade attempt only if its old evidence actually named this target.
  const legacyTarget = evidence.reviewed_release?.target_sha || evidence.unfinished_update?.target_sha
  const compatibleLegacy = (!rollbackTarget || legacyTarget === rollbackTarget)
    && (!installedBlocker || (legacyTarget || evidence.installed_release) === installedBlocker)
  const admissionPending = !!pendingRepairs?.has(fingerprint)
  const { repair, repairActive, attempt } = useAgentRepair({
    surfaceKey: `platform-update:${fingerprint}`, legacySurfaceKey: 'platform-update',
    legacyFingerprint: !maintenance && !restartEpisode && compatibleLegacy ? legacyFingerprint : null, fingerprint, admissionPending,
    prompt: buildPlatformUpdateRepairPrompt(rollbackTarget ? { ...evidence, rollback_target: rollbackTarget }
      : installedBlocker ? { ...evidence, installed_release: installedBlocker, replacement: null } : evidence, targetSha ?? null),
  })
  const previousChatId = confirmedRepair?.fingerprint === fingerprint ? confirmedRepair.chatId
    : attempt?.phase === 'agent-directed' ? attempt.chatId : null
  const unavailable = unavailableChatId === previousChatId
    || (confirmedRepair?.unavailable && confirmedRepair.chatId === previousChatId)
  const reopenChatId = onRepairReady && !unavailable
    ? previousChatId : null
  const block = repairAdmissionBlock?.(context)
  async function recheck(reason) {
    await recheckRepairStatus?.()
    if (reason === 'changed') await onRefreshPlan?.()
  }
  const start = async () => {
    const reason = repairAdmissionBlock?.(context)
    if (reason) return recheck(reason)
    if (reopenChatId) return onRepairReady(reopenChatId)
    const admission = beginRepairAdmission?.(fingerprint, context)
    if (beginRepairAdmission && !admission) return
    let agent
    try {
      agent = attempt?.agent || await chooseAgent()
    } finally {
      if (!agent) admission?.finish()
    }
    if (agent) await repair({ agent, archiveOnGoalComplete: true, settingsUpdateRepair: true, onRepairReady, admission })
  }
  const opening = repairActive || admissionPending
  return <>
    <button ref={buttonRef} type="button" className={className} disabled={disabled || opening} onClick={start}>
      {opening ? 'Opening chat…' : block ? 'Recheck status' : reopenChatId ? 'Open chat' : label}
    </button>
    {block && <p role="status" className="platform-updates__description">
      {block === 'changed' ? 'The update details changed. Recheck before starting a repair.'
        : 'Möbius couldn’t verify the update status. Recheck before starting a repair.'}
    </p>}
    {attempt?.phase === 'agent-failed' && <p role="status" className="platform-updates__description">Couldn’t open the chat. Try again; the same request will be reused.</p>}
    {agentPicker}
  </>
}
