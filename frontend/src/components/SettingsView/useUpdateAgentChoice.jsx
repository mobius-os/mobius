/** A per-job agent choice; closing the picker never starts or changes a chat. */
import { useCallback, useEffect, useRef, useState } from 'react'
import AgentChooserDialog from '../ui/AgentChooserDialog.jsx'

const START_AGENT = {
  confirmLabel: 'Start update agent',
  notice: 'Uses your latest chat agent. Completed jobs are kept in Archived.',
}

export default function useUpdateAgentChoice() {
  // The open picker's wording: starting a job now, or saving one for later.
  const [wording, setWording] = useState(null)
  const pending = useRef(null)
  const chooseAgent = useCallback((options = START_AGENT) => {
    if (pending.current) return pending.current.promise
    let resolve
    const promise = new Promise(done => { resolve = done })
    pending.current = { promise, resolve }
    setWording(options)
    return promise
  }, [])
  const settle = useCallback(choice => {
    const request = pending.current
    pending.current = null
    setWording(null)
    request?.resolve(choice)
  }, [])
  const cancelChoice = useCallback(() => settle(null), [settle])
  useEffect(() => () => {
    pending.current?.resolve(null)
    pending.current = null
  }, [])
  return {
    chooseAgent,
    cancelChoice,
    agentPicker: wording
      ? <AgentChooserDialog
        title="Update agent"
        description={wording.notice}
        confirmLabel={wording.confirmLabel}
        onChoose={settle}
        onCancel={cancelChoice}
      />
      : null,
  }
}
