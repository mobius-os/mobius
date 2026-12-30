import { useLayoutEffect, useRef, useState } from 'react'
import { ownerBlockInUse, workedEntryIds } from './ownerRequests.js'
import { ownerRequestsRecord } from './ownerRequestsStore.js'

/**
 * Whether the chat's open questions step aside: while the agent works
 * (`underway`) they are not drawn, and they come back below its reply when it
 * is done. Decided once per stretch of work, when it starts (or when the view
 * first has questions during it): with the owner in the middle of answering one
 * (ownerBlockInUse) the block stays for all of it, so nothing they do there,
 * a pick undone or a tap elsewhere, takes it from under them. An answer or a
 * Restart press the server refuses meanwhile brings the block back, to say so.
 *
 * Decided in a layout effect, with the block still in the page: `onStepAside`
 * can hold the reader's place, and the render that takes the block out follows
 * before anything is painted.
 */
export default function useOwnerBlockAside({ chatId, underway, requests, held, rowEl, onStepAside }) {
  const [decided, setDecided] = useState(null)
  const sentRef = useRef([])
  const undecided = underway && decided == null && requests.length > 0
  useLayoutEffect(() => {
    if (!underway) { setDecided(null); return }
    if (!undecided) return
    const { state } = ownerRequestsRecord(chatId)
    const inUse = ownerBlockInUse(requests, state, workedEntryIds(rowEl))
    sentRef.current = Object.keys(state.held)
    if (!inUse) onStepAside?.()
    setDecided(inUse ? 'stays' : 'aside')
  }, [underway, undecided]) // eslint-disable-line react-hooks/exhaustive-deps -- decided once per stretch of work
  useLayoutEffect(() => {
    if (decided !== 'aside') return
    const { state } = ownerRequestsRecord(chatId)
    const refused = id => !held[id] && (state.error || state.notes[id])
    if (requests.some(({ id }) => sentRef.current.includes(id) && refused(id))) setDecided('stays')
  }, [decided, held]) // eslint-disable-line react-hooks/exhaustive-deps -- a refusal takes its answers out of `held`
  return underway && decided === 'aside'
}
