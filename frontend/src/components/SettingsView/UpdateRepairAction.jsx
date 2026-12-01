/** Update-specific evidence uses the shared retry-safe agent repair lifecycle. */
import useAgentRepair from '../../hooks/useAgentRepair.js'
import { errorRecoveryFingerprint } from '../../lib/errorRecovery.js'
import useUpdateAgentChoice from './useUpdateAgentChoice.jsx'
import { buildPlatformUpdateRepairPrompt, platformUpdateRepairEvidence, platformUpdateRepairFingerprint } from '../../lib/platformUpdateRepair.js'
import { reviewedUpdateUsesContainerRebuild } from '../../lib/platformUpdateState.js'

export default function UpdateRepairAction({ preview, platform, rebuild, error, errorCode, restartTarget, disabled, buttonRef, confirmedRepair, unavailableChatId, beginRepairAdmission, pendingRepairs, onRepairReady, className = 'settings__btn settings__btn--sm', label = 'Ask Möbius' }) {
  const { chooseAgent, agentPicker } = useUpdateAgentChoice()
  // Recovery belongs to the blocked replacement, not to an unrelated Apply
  // review. Use the same evidence for the prompt, fingerprint and chat link.
  const recovery = rebuild?.state === 'needs_recovery'
  const review = recovery ? null : preview
  const evidence = platformUpdateRepairEvidence(recovery
    ? { rebuild } : { preview: review, platform, rebuild, error, errorCode })
  // The server identifies a source rollback by the failed release. Local
  // request errors, the selected release and restart readiness can all change
  // while that same rollback still needs attention.
  const rollbackTarget = platform?.state === 'rolled_back' && !recovery
    && (!review?.target_sha || review.target_sha === platform.rollback_target_sha)
    ? platform.rollback_target_sha : null
  const fingerprint = rollbackTarget
    ? errorRecoveryFingerprint('platform-update', JSON.stringify({ rollbackTarget }))
    : platformUpdateRepairFingerprint(evidence)
  const replacementTarget = !rollbackTarget && !review ? evidence.replacement?.expected_sha : null
  const context = {
    preview: review, targetSha: rollbackTarget || review?.target_sha || replacementTarget || restartTarget,
    operation: replacementTarget ? 'replacement' : restartTarget ? 'finish' : review?.operation,
    kind: restartTarget ? 'restart'
      : !rollbackTarget && (reviewedUpdateUsesContainerRebuild(review) || evidence.replacement) ? 'rebuild' : 'apply',
  }
  const admissionPending = !!pendingRepairs?.has(fingerprint)
  const { repair, repairActive, attempt } = useAgentRepair({
    surfaceKey: 'platform-update', fingerprint, admissionPending,
    prompt: buildPlatformUpdateRepairPrompt(rollbackTarget ? { ...evidence, rollback_target: rollbackTarget } : evidence),
  })
  const previousChatId = confirmedRepair?.fingerprint === fingerprint ? confirmedRepair.chatId
    : attempt?.phase === 'agent-directed' ? attempt.chatId : null
  const unavailable = unavailableChatId === previousChatId
    || (confirmedRepair?.unavailable && confirmedRepair.chatId === previousChatId)
  const reopenChatId = onRepairReady && !unavailable
    ? previousChatId : null
  const start = async () => {
    if (reopenChatId) return onRepairReady(reopenChatId)
    const agent = attempt?.agent || await chooseAgent()
    if (!agent) return
    const admission = beginRepairAdmission?.(fingerprint, context)
    if (beginRepairAdmission && !admission) return
    await repair({ agent, archiveOnGoalComplete: true, onRepairReady, admission })
  }
  const opening = repairActive || admissionPending
  return <>
    <button ref={buttonRef} type="button" className={className} disabled={disabled || opening} onClick={start}>
      {opening ? 'Opening chat…' : reopenChatId ? 'Open chat' : label}
    </button>
    {attempt?.phase === 'agent-failed' && <p role="status" className="platform-updates__description">Couldn’t open the chat. Try again; the same request will be reused.</p>}
    {agentPicker}
  </>
}
