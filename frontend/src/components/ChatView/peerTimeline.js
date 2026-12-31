/* Project retained peer mail onto transcript boundaries without changing delivery or stored messages. */
import { isAgentWorkBlock } from './activityGrouping.js'
import { keepUnchangedEntries, keepUnchangedMessages } from './chatMessageList.js'
import { parseApiTimestamp } from '../../lib/dateTimeFormat.js'
import { PAUSE_RECORD_BLOCK } from './chatRuntimeState.js'
import { assistantReplyRoot } from './steerContinuity.js'

/** Stored coordinates of one projected block. Recorded positions name a
 * boundary in the stored message's blocks; projections that renumber those
 * blocks (the compact transcript and assistant-fragment folding) declare the
 * stored range each emitted block came from. */
export function storedBlockRange(item) {
  if (item?.type === 'activity' && Number.isInteger(item.start) && Number.isInteger(item.end)) {
    return { start: item.start, end: item.end }
  }
  if (Number.isInteger(item?.raw_index)) return { start: item.raw_index, end: item.raw_index + 1 }
  return null
}

const NO_ACTIVITY_EVENTS = Object.freeze([])

/** Merge loaded activity pages into unique events. The result's identity is
 * the transcript-source signal for ChatView's scroll re-hold, so it changes
 * only with content: query structural sharing keeps `pages` stable across
 * identical refetches, and every empty read shares one array. */
export function activityEventsFromPages(pages) {
  const events = [...new Map((pages || []).flatMap(page => page.events).map(event => [event.id, event])).values()]
  return events.length ? events : NO_ACTIVITY_EVENTS
}

export function peerTime(value) {
  return typeof value === 'number' ? value : parseApiTimestamp(value)
}

// Older hidden carriers are the only retained copy of some exchanges. Read only
// the platform-owned carrier kind, never owner prose containing the same tags.
export function carrierMessages(message) {
  if (!message?.hidden || message.kind !== 'peer_message') return []
  const content = message.content || ''
  const start = content.indexOf('<agent_coordination>')
  const end = content.lastIndexOf('</agent_coordination>')
  if (start < 0 || end <= start) return []
  try {
    const payload = JSON.parse(content.slice(start + 20, end).trim())
    return Array.isArray(payload.messages) ? payload.messages.filter(m => m?.id && typeof m.body === 'string') : []
  } catch {
    // A damaged historical carrier must not take down the owner's transcript.
    return []
  }
}

const isReply = msg => msg.role === 'assistant' && !msg.hidden && msg.id != null

/** Where mail that arrived outside any reply's text shows: at the start of
 *  the reply that received it, the first one still unfinished when it arrived.
 *  `liveReplyId` names the running reply, which the messages may not hold yet.
 *  A run steered partway leaves several replies that all carry the run's end,
 *  so each but the last ended where the next message begins.
 *  Null while no such reply exists: mail that waits for the next turn
 *  is drawn with that turn, so it never pushes what is already on screen. */
export function receivingPosition(messages, arrival, liveReplyId = null, from = 0) {
  const replies = messages.filter((msg, index) => index >= from && isReply(msg)
    && !(msg.blocks?.length && msg.blocks.every(block => block.type === PAUSE_RECORD_BLOCK)))
  const running = replies.some(msg => msg.id === liveReplyId && msg.run_ended_ts != null) ? null : liveReplyId
  const lastOfRun = new Map(replies.map(msg => [assistantReplyRoot(msg), msg.id]))
  if (running) lastOfRun.set(assistantReplyRoot({ role: 'assistant', id: running }), running)
  const endOf = msg => lastOfRun.get(assistantReplyRoot(msg)) === msg.id
    ? msg.run_ended_ts ?? msg.ts
    : messages[messages.indexOf(msg) + 1]?.ts ?? msg.ts
  const id = replies.find(msg => msg.id === running || endOf(msg) > arrival)?.id ?? running
  return id == null ? null : { assistant_message_id: id, block_index: 0 }
}

/** Where a helper launched outside any recorded place shows: at the end of
 *  the reply before it, else as mail does. */
export function launchedPosition(messages, launched, liveReplyId = null) {
  const reply = messages.findLast(msg => isReply(msg) && msg.ts <= launched)
  if (!reply) return receivingPosition(messages, launched, liveReplyId)
  const last = reply.blocks?.at(-1)
  return { assistant_message_id: reply.id, block_index: storedBlockRange(last)?.end ?? Math.max(1, reply.blocks?.length || 0) }
}

/** Every event under the reply that shows it, each reply's in arrival order. */
export function positionedByReply(notes) {
  const positions = new Map()
  for (const note of notes) {
    const id = note.display_position.assistant_message_id
    positions.set(id, [...(positions.get(id) || []), note])
  }
  for (const rows of positions.values()) {
    rows.sort((a, b) => peerTime(a.created_at) - peerTime(b.created_at) || String(a.activityId || a.id).localeCompare(String(b.activityId || b.id)))
  }
  return positions
}

export function projectPeerTimeline(messages, history, chatId, activeTools = [], liveReplyId = null) {
  const records = new Map(history.map(m => [m.id, m]))
  const delivered = new Map()
  messages.forEach((msg, index) => {
    for (const note of carrierMessages(msg)) {
      delivered.set(note.id, { index, mode: msg.steered ? 'during_work' : 'next_turn' })
      if (!records.has(note.id)) records.set(note.id, { ...note, created_at: msg.ts })
    }
  })
  const ordered = [...records.values()].sort((a, b) => peerTime(a.created_at) - peerTime(b.created_at) || a.id.localeCompare(b.id))
  const tools = new Map()
  const represented = new Set()
  // Historical tool markers preserve body but not the mailbox ID. Match one
  // exact outgoing receipt per marker, inside that assistant segment's time range.
  const receiptSegments = [...messages, { ts: messages.at(-1)?.ts ?? 0, blocks: activeTools }]
  receiptSegments.forEach((msg, index) => {
    const next = messages[index + 1]?.ts ?? Infinity
    for (const block of msg.blocks || []) {
      const pm = block.peer_message
      if (pm?.status !== 'sent' || !block.tool_use_id || tools.has(block.tool_use_id)) continue
      // A receipt names its send, which joins the card to that send's rows
      // whatever their text; the oldest markers match one exact body. The
      // rows must fall in this segment's time range. A send id is chosen by
      // the agent and unique only within one run: a current receipt names
      // its run, and an older one joins only rows that all come from one run.
      // Neither compares a recipient's name, which is resolved for the reader
      // when read and changes once a chat is shared; only a marker without a
      // send id checks its saved names.
      const ofThisSend = pm.send_id
        ? note => note.send_id === pm.send_id && (!pm.run_id || note.sender_run_id === pm.run_id)
          && Boolean(note.broadcast) === Boolean(pm.broadcast)
        : note => note.body === pm.body
          && (pm.broadcast ? note.broadcast : !note.broadcast && (!pm.peers?.length || pm.peers.includes(note.recipient_name)))
      const candidates = ordered.filter(note => !represented.has(note.id)
        && note.sender_chat_id === chatId && ofThisSend(note)
        && peerTime(note.created_at) >= msg.ts && peerTime(note.created_at) <= next)
      if (!candidates.length) continue
      if (pm.send_id && !pm.run_id && new Set(candidates.map(note => note.sender_run_id)).size > 1) continue
      const matches = candidates.slice(0, pm.count || 1)
      tools.set(block.tool_use_id, matches)
      matches.forEach(note => represented.add(note.id))
    }
  })
  const placed = []
  for (const note of ordered) {
    if (represented.has(note.id)) continue
    let shown = note
    if (!note.display_position?.assistant_message_id) {
      const arrival = peerTime(note.created_at)
      if (!Number.isFinite(arrival)) continue
      const delivery = delivered.get(note.id)
      // Do not pull unseen older history ahead of the loaded transcript window.
      if (!delivery && messages.length && arrival < messages[0].ts) continue
      const position = receivingPosition(messages, delivery ? -Infinity : arrival, liveReplyId, delivery?.index)
      if (!position) continue
      shown = { ...note, observedDelivery: delivery?.mode, display_position: position }
    }
    placed.push(shown)
    tools.set(`peer-${note.id}`, [shown])
  }
  return { tools, positions: positionedByReply(placed) }
}

/** The mailbox id of a timeline note: activity events carry it as message_id. */
export function peerNoteMessageId(note) {
  return note?.message_id ?? note?.id
}

export function peerRecordTool(note, chatId) {
  const sent = note.sender_chat_id === chatId
  return {
    type: 'tool', status: 'done', tool: 'PeerMessage',
    peer_message: sent ? {
      direction: 'send', status: 'sent', peers: [note.recipient_name || 'Agent'],
      count: 1, kind: note.kind, delivery: note.delivery, body: note.body, body_truncated: Boolean(note.truncated), broadcast: note.broadcast,
    } : {
      direction: 'read', status: 'received', count: 1,
      notes: [{ sender: note.sender_name || 'Agent', body: note.body, kind: note.kind, delivery: note.delivery, body_truncated: Boolean(note.truncated) }],
    },
  }
}

const isTransparentActivitySeparator = block => (
  block?.type === 'text' && typeof block.content === 'string' && !block.content.trim()
)

export const isActivityBlock = block => (
  isAgentWorkBlock(block) || isTransparentActivitySeparator(block)
)

export function withStoredBlockIndex(block, index) {
  return storedBlockRange(block) ? block : { ...block, raw_index: index }
}

/** The timeline is projected again on every refresh and every sent message.
 *  Whatever comes out equal keeps its earlier object, so the replies beside an
 *  unchanged note do not redraw with it. */
export function keepUnchangedTimeline(prior, next) {
  if (!prior) return next
  const messages = keepUnchangedMessages(prior.messages, next.messages)
  const tools = keepUnchangedEntries(prior.tools, next.tools)
  const positions = keepUnchangedEntries(prior.positions, next.positions)
  return messages === prior.messages && tools === prior.tools
    && positions === prior.positions && next.activityEvents === prior.activityEvents
    ? prior : { ...next, messages, tools, positions }
}
