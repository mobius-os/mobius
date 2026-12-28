/* A steered message is on its way until the agent takes it, which a compaction
   can hold up for many seconds. Its transcript row says so underneath; while
   that line is out of view, a foot row shows the message instead. */
import { useEffect, useState } from 'react'
import { DoubleChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import { stripAugmentation } from './msgText.js'
import { queuedFilesLabel, queuedPreview } from './queuedPreview.js'

// A steer the agent takes at once needs no notice.
export const STEER_NOTICE_DELAY_MS = 700

function useSlow(alreadyShown = false) {
  const [slow, setSlow] = useState(alreadyShown)
  useEffect(() => {
    if (slow) return undefined
    const timer = setTimeout(() => setSlow(true), STEER_NOTICE_DELAY_MS)
    return () => clearTimeout(timer)
  }, [slow])
  return slow
}

/** The line under the message's transcript row. ChatView watches `noteRef` to
 * tell whether the owner can see it, so the line is there from the start.
 * `concealed` while the row's time and Copy take the same place. */
export function SteerSendingNote({ noteRef, concealed }) {
  const slow = useSlow()
  return (
    <span
      ref={noteRef}
      className={`chat__steer-status${concealed ? ' chat__steer-status--concealed' : ''}`}
      role="status"
    >
      {slow && 'Sending…'}
    </span>
  )
}

/** The foot row. `fromQueue`: the message had a queued row, which this one
 * replaces without a gap. The transcript line announces it, so this does not. */
export function SteerSendingRow({ message, fromQueue }) {
  const slow = useSlow(fromQueue)
  if (!slow) return null
  const text = queuedPreview(stripAugmentation(message.content || '')).preview
    || queuedFilesLabel(message.attachments)
  return (
    <div className={`queued queued--single queued--sending${fromQueue ? ' queued--in-place' : ''}`}>
      <div className="queued__line">
        <div className="queued__toggle queued__toggle--static">
          <DoubleChevronRight className="queued__icon" width={14} height={14} aria-hidden="true" />
          <span className="queued__text">{text}</span>
          <span className="queued__sending">Sending…</span>
        </div>
      </div>
    </div>
  )
}
