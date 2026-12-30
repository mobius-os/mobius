/* MessageMetaRow keeps a message's time and actions in one row: its time,
   Copy, and on an answer's reply footer (`side="start"`) Branch and any
   References (its children). Beside an owner message's bubble it is revealed
   on tap, after the `name` of whoever else wrote it; a reply footer reads how long ago the answer settled (or, until
   that is known, began), aligned with the reply's prose, and appears when the
   reply is tapped, keyboard-focused, or hovered with a fine pointer.
   `copy(button)` returns the clipboard payload (see MessageCopyButton), or
   `copyText` copies that plain text, and `copyPending` shows Copy disabled
   until the full text is loaded; `branch()` opens a new chat continuing
   through this reply; `more` is the menu of what apps add to it.
   The row is memoised: the transcript re-renders on every streamed frame, and
   an owner row's props (time, text, visibility) do not change with it, so a
   caller passes `copyText` rather than a fresh reader each render. */
import { memo, useMemo } from 'react'
import MessageBranchButton from './MessageBranchButton.jsx'
import MessageCopyButton from './MessageCopyButton.jsx'
import { formatDateTime, formatRecentDateTime } from '../../lib/dateTimeFormat.js'
import { useMinuteNow } from './countdownClock.js'

function MessageMetaRow({
  name = '',
  timestamp,
  timeIsStart = false,
  copy: readCopy,
  copyText,
  copyPending = false,
  branch,
  more,
  side = 'end',
  visible,
  children,
}) {
  const footer = side === 'start'
  // One shared minute clock serves every footer showing a relative time.
  const now = useMinuteNow(footer && !!timestamp)
  const readText = useMemo(() => (copyText ? () => ({ plainText: copyText }) : null), [copyText])
  const copy = readCopy || readText
  // A reply's start row is a line of its own, so it renders even with nothing
  // to show yet (a streaming reply); the overlay row beside a bubble does not.
  if (!footer && !timestamp && !copy) return null

  // A footer time that is only when the reply began says so.
  const recent = timestamp && formatRecentDateTime(timestamp, now)
  const time = timestamp && (footer
    ? <time className="chat__ts" title={`${timeIsStart ? 'Started ' : ''}${formatDateTime(timestamp)}`}>
      {timeIsStart ? `Started ${recent === 'Just now' ? 'just now' : recent}` : recent}
    </time>
    : <time className="chat__ts">{formatDateTime(timestamp)}</time>)
  // CSS owns hiding: a hidden owner row leaves the focus order and the
  // accessibility tree, and a revealed one rejoins both; the reply footer
  // stays reachable by keyboard while transparent.
  return (
    <div
      className={`chat__msg-meta chat__msg-meta--${side}${visible ? ' chat__msg-meta--visible' : ''}`}
    >
      {name && <span className="chat__ts">{name}</span>}
      {time}
      {(copy || copyPending) && <MessageCopyButton read={copy} pending={copyPending} />}
      {branch && <MessageBranchButton branch={branch} />}
      {more}
      {children}
    </div>
  )
}

export default memo(MessageMetaRow)
