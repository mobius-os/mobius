/* Activity is a read-only projection, not conversation or permission to resume. */
import { launchedPosition, peerTime, positionedByReply, projectPeerTimeline } from './peerTimeline.js'

// One display copy per helper event, so a row that carries the event keeps its
// identity across recomputes and its memoized answer does not render again.
const helperNotes = new WeakMap()
function helperNote(event, position = event.display_position) {
  let note = helperNotes.get(event)
  const at = note?.display_position
  if (at?.assistant_message_id !== position.assistant_message_id || at.block_index !== position.block_index) {
    helperNotes.set(event, note = { ...event, activityId: event.id, display_position: position })
  }
  return note
}

/** `positions`: each reply's events by the place they show at. */
export function projectChatActivity(messages, events, chatId, activeTools = [], liveReplyId = null) {
  const unique = new Map(events.map(event => [event.id, event]))
  const peers = [...unique.values()].filter(event => event.type === 'peer_message').map(event => ({
    ...event,
    // The activity envelope namespaces IDs; legacy carriers retain mailbox IDs.
    id: event.id.replace(/^peer:/, ''),
  }))
  const mail = projectPeerTimeline(messages, peers, chatId, activeTools, liveReplyId)
  const placed = [...mail.positions.values()].flat()
    .map(note => ({ ...note, type: 'peer_message', activityId: `peer:${note.id}` }))
  for (const event of unique.values()) {
    if (event.type !== 'helper_result') continue
    if (event.display_position?.assistant_message_id) {
      placed.push(helperNote(event))
      continue
    }
    const arrival = peerTime(event.created_at)
    if (!Number.isFinite(arrival) || (messages.length && arrival < messages[0].ts)) continue
    const position = launchedPosition(messages, arrival, liveReplyId)
    if (position) placed.push(helperNote(event, position))
  }
  return { tools: mail.tools, positions: positionedByReply(placed) }
}
