/** Update-specific evidence uses the shared retry-safe agent repair lifecycle. */
import { useEffect } from 'react'
import useAgentRepair from '../../hooks/useAgentRepair.js'
import useUpdateAgentChoice from './useUpdateAgentChoice.jsx'
import { buildPlatformUpdateRepairPrompt, platformUpdateRepairEvidence, platformUpdateRepairFingerprint } from '../../lib/platformUpdateRepair.js'

/** One update repair: start it, whether it is opening, and whether opening its
 * chat failed. Callers place the button and the failure note themselves, so a
 * Settings row can keep the note out of its narrow actions column. With
 * `enabled` false (nothing needs repair) it reads no saved attempt: reading
 * under another failure's fingerprint would discard that attempt. A repair
 * lasts only while it is enabled: once nothing needs repair, the open agent
 * picker closes and a chat still being created is cancelled. */
export function useUpdateRepair({ preview, platform, rebuild, error, errorCode, enabled = true, onRepairReady }) {
  const { chooseAgent, cancelChoice, agentPicker } = useUpdateAgentChoice()
  const evidence = platformUpdateRepairEvidence({ preview, platform, rebuild, error, errorCode })
  const fingerprint = enabled ? platformUpdateRepairFingerprint(evidence) : null
  const { repair, cancel, repairActive, attempt } = useAgentRepair({
    surfaceKey: 'platform-update', fingerprint,
    prompt: buildPlatformUpdateRepairPrompt(evidence),
  })
  useEffect(() => {
    if (!enabled) return undefined
    return () => {
      cancelChoice()
      cancel()
    }
  }, [cancel, cancelChoice, enabled])
  const start = async () => {
    const agent = attempt?.agent || await chooseAgent()
    if (!agent) return
    await repair({ agent, archiveOnGoalComplete: true, onRepairReady })
  }
  return { start, repairActive, failed: attempt?.phase === 'agent-failed', agentPicker }
}

export function UpdateRepairFailedNote() {
  return <p role="status" className="platform-updates__description">Couldn’t open the chat. Try again; the same request will be reused.</p>
}

export default function UpdateRepairAction({ preview, platform, rebuild, error, errorCode, disabled, buttonRef, onRepairReady, className = 'settings__btn settings__btn--sm', label = 'Ask Möbius' }) {
  const { start, repairActive, failed, agentPicker } = useUpdateRepair({ preview, platform, rebuild, error, errorCode, onRepairReady })
  return <>
    <button ref={buttonRef} type="button" className={className} disabled={disabled || repairActive} onClick={start}>
      {repairActive ? 'Opening chat…' : label}
    </button>
    {failed && <UpdateRepairFailedNote />}
    {agentPicker}
  </>
}
