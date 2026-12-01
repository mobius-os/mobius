/** Update-specific evidence uses the shared retry-safe agent repair lifecycle. */
import useAgentRepair from '../../hooks/useAgentRepair.js'
import { errorRecoveryFingerprint } from '../../lib/errorRecovery.js'
import useUpdateAgentChoice from './useUpdateAgentChoice.jsx'
import { buildPlatformUpdateRepairPrompt, platformUpdateRepairEvidence, platformUpdateRepairFingerprint } from '../../lib/platformUpdateRepair.js'
import { reviewedUpdateUsesContainerRebuild } from '../../lib/platformUpdateState.js'

export default function UpdateRepairAction({ preview, platform, rebuild, error, errorCode, disabled, buttonRef, confirmedRepair, onRepairReady, className = 'settings__btn settings__btn--sm', label = 'Ask Möbius' }) {
  const { chooseAgent, agentPicker } = useUpdateAgentChoice()
  const evidence = platformUpdateRepairEvidence({ preview, platform, rebuild, error, errorCode })
  // The server identifies a source rollback by the failed release. Local
  // request errors, the selected release and restart readiness can all change
  // while that same rollback still needs attention.
  const rollbackTarget = platform?.state === 'rolled_back' && rebuild?.state !== 'needs_recovery'
    && (!preview?.target_sha || preview.target_sha === platform.rollback_target_sha)
    ? platform.rollback_target_sha : null
  const fingerprint = rollbackTarget
    ? errorRecoveryFingerprint('platform-update', JSON.stringify({ rollbackTarget }))
    : platformUpdateRepairFingerprint(evidence)
  const { repair, repairActive, attempt } = useAgentRepair({
    surfaceKey: 'platform-update', fingerprint,
    prompt: buildPlatformUpdateRepairPrompt(rollbackTarget ? { ...evidence, rollback_target: rollbackTarget } : evidence),
  })
  const previousChatId = confirmedRepair?.fingerprint === fingerprint ? confirmedRepair.chatId
    : attempt?.phase === 'agent-directed' ? attempt.chatId : null
  const reopenChatId = onRepairReady && !(confirmedRepair?.unavailable && confirmedRepair.chatId === previousChatId)
    ? previousChatId : null
  const replacementTarget = !rollbackTarget && !preview ? evidence.replacement?.expected_sha : null
  const openConfirmedChat = onRepairReady ? chatId => onRepairReady(chatId, fingerprint, {
    preview, targetSha: rollbackTarget || preview?.target_sha || replacementTarget,
    operation: replacementTarget ? 'replacement' : preview?.operation,
    kind: !rollbackTarget && (reviewedUpdateUsesContainerRebuild(preview) || evidence.replacement) ? 'rebuild' : 'apply',
  }) : undefined
  const start = async () => {
    if (reopenChatId) return openConfirmedChat(reopenChatId)
    const agent = attempt?.agent || await chooseAgent()
    if (!agent) return
    await repair({ agent, archiveOnGoalComplete: true, onRepairReady: openConfirmedChat })
  }
  return <>
    <button ref={buttonRef} type="button" className={className} disabled={disabled || repairActive} onClick={start}>
      {repairActive ? 'Opening chat…' : reopenChatId ? 'Open chat' : label}
    </button>
    {attempt?.phase === 'agent-failed' && <p role="status" className="platform-updates__description">Couldn’t open the chat. Try again; the same request will be reused.</p>}
    {agentPicker}
  </>
}
