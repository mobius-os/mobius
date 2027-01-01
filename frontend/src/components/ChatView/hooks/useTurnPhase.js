import { useCallback, useRef, useState } from 'react'

/** Whether this chat's turn is running, in one record:
 *  - `idle`: no turn;
 *  - `claimed`: this tab started one the server has not named yet, or still
 *    follows one a read no longer shows;
 *  - `running`: the server said so.
 *  `phaseRef` always holds the newest value, for callbacks that act between
 *  renders. The open stream is the only other evidence of a turn; ChatView
 *  combines the two once, as `turnActive`. */
export default function useTurnPhase(initiallyRunning) {
  const [phase, setPhaseState] = useState(initiallyRunning ? 'running' : 'idle')
  const phaseRef = useRef(phase)
  const setPhase = useCallback((next) => {
    phaseRef.current = next
    setPhaseState(next)
  }, [])
  return { phase, phaseRef, setPhase }
}
