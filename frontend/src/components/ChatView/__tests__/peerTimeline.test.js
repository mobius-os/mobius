import test from 'node:test'
import assert from 'node:assert/strict'
import {
  activityEventsFromPages,
  carrierMessages,
  keepUnchangedTimeline,
  mergeProjectedActivity,
  peerRecordTool,
  peerTime,
  projectPeerTimeline,
} from '../peerTimeline.js'
const note = (id, ts, extras = {}) => ({ id, created_at: ts, sender_chat_id: 'peer', recipient_chat_id: 'chat', sender_name: 'Other agent', body: 'A decision-changing note', kind: 'finding', ...extras })
const carrier = (notes, extras = {}) => ({ role: 'user', hidden: true, kind: 'peer_message', ts: 2000, steered: true, content: `<agent_coordination>\n${JSON.stringify({ messages: notes })}\n</agent_coordination>`, ...extras })

test('only typed hidden carriers can become incoming mail, never owner text', () => {
  const msg = carrier([note('one', 1500)])
  assert.equal(carrierMessages(msg).length, 1)
  assert.deepEqual(carrierMessages({ ...msg, hidden: false }), [])
  assert.deepEqual(carrierMessages({ ...msg, kind: 'continuation' }), [])
  assert.deepEqual(carrierMessages({ ...msg, content: '<agent_coordination>{bad}</agent_coordination>' }), [])
})
test('steered notes retain their exact boundary even after mailbox retention', () => {
  const input = [{ role: 'assistant', ts: 1000 }, carrier([note('one', 1500)]), { role: 'assistant', ts: 3000 }]
  const result = projectPeerTimeline(input, [], 'chat')
  assert.equal(result.slots.get(1)[0].observedDelivery, 'during_work')
  assert.equal(input[1].hidden, true)
})
test('mailbox and hidden carrier are one row; delivery evidence wins over requested delivery', () => {
  const msg = note('one', 1500, { delivery: 'next_turn' })
  const result = projectPeerTimeline([{ ts: 1000 }, carrier([msg])], [msg, msg], 'chat')
  assert.equal(result.slots.get(1).length, 1)
  assert.equal(result.slots.get(1)[0].observedDelivery, 'during_work')
})
test('quiet incoming mail appears without inventing a model read receipt', () => {
  const result = projectPeerTimeline([{ ts: 1000 }, { ts: 3000 }], [note('quiet', 2500, { delivery: 'next_turn' })], 'chat')
  assert.equal(result.slots.get(1)[0].observedDelivery, undefined)
  assert.equal(result.slots.get(1)[0].delivery, 'next_turn')
})
test('existing outgoing tool receipt gets metadata rather than a duplicate timeline row', () => {
  const sent = note('sent', 1500, { sender_chat_id: 'chat', recipient_chat_id: 'peer', recipient_name: 'Other agent' })
  const tool = { tool_use_id: 'tool', peer_message: { status: 'sent', body: sent.body, count: 1, peers: ['Other agent'] } }
  const result = projectPeerTimeline([{ ts: 1000, blocks: [tool] }, { ts: 3000 }], [sent], 'chat')
  assert.equal(result.tools.get('tool')[0].id, 'sent')
  assert.equal(result.slots.size, 0)
})
test('active tool receipts also deduplicate before the durable mirror catches up', () => {
  const sent = note('sent', 1500, { sender_chat_id: 'chat', recipient_name: 'Other agent' })
  const tool = { tool_use_id: 'live', peer_message: { status: 'sent', body: sent.body, count: 1 } }
  const result = projectPeerTimeline([{ ts: 1000 }], [sent], 'chat', [tool])
  assert.equal(result.tools.get('live')[0].id, 'sent')
  assert.equal(result.slots.size, 0)
})
test('a receipt joins every stored row of its send by send id, whatever the bodies', () => {
  const rows = ['a', 'b', 'c'].map(id => note(id, 1500, { send_id: 'send-1', sender_chat_id: 'chat', recipient_chat_id: id, recipient_name: `Agent ${id}`, body: 'Head of a long note   ' }))
  const other = note('other', 1500, { send_id: 'send-2', sender_chat_id: 'chat', body: 'Head of a long note…' })
  const tool = { tool_use_id: 'tool', peer_message: { status: 'sent', body: 'Head of a long note…', count: 3, peers: ['Agent a'], send_id: 'send-1' } }
  const result = projectPeerTimeline([{ ts: 1000, blocks: [tool] }, { ts: 3000 }], [...rows, other], 'chat')
  assert.deepEqual(result.tools.get('tool').map(row => row.id), ['a', 'b', 'c'])
  assert.equal(result.slots.get(1)[0].id, 'other')
})
test('the same agent-chosen send id in two runs joins each card to its own rows', () => {
  const sent = (id, ts, body) => note(id, ts, { send_id: 'status', sender_chat_id: 'chat', recipient_chat_id: 'peer', recipient_name: 'Other agent', body })
  const first = { tool_use_id: 'first', peer_message: { status: 'sent', body: 'Run one', count: 1, peers: ['Other agent'], send_id: 'status' } }
  const second = { tool_use_id: 'second', peer_message: { status: 'sent', body: 'Run two', count: 1, peers: ['Other agent'], send_id: 'status' } }
  const messages = [{ ts: 1000, blocks: [first] }, { ts: 3000, blocks: [second] }, { ts: 5000 }]
  const result = projectPeerTimeline(messages, [sent('one', 1500, 'Run one'), sent('two', 3500, 'Run two')], 'chat')
  assert.deepEqual(result.tools.get('first').map(row => row.id), ['one'])
  assert.deepEqual(result.tools.get('second').map(row => row.id), ['two'])
})
// Activity names each end for its reader at read time: a chat hidden when the
// note was sent reads by its title once it is shared.
const sentRow = (id, run, name) => ({ ...note(`peer:${id}`, 1500, { send_id: 'status', sender_run_id: run, sender_chat_id: 'chat', recipient_chat_id: 'peer', recipient_name: name }), message_id: id })
const statusReceipt = extras => ({ tool_use_id: 'tool', peer_message: { status: 'sent', body: 'A decision-changing note', count: 1, peers: ['an agent of the owner'], send_id: 'status', ...extras } })
test('a receipt stays joined to its send when a recipient is named differently on read', () => {
  const sameIdOtherRun = sentRow('row-2', 'run-b', 'an agent of the owner')
  const result = projectPeerTimeline([{ ts: 1000, blocks: [statusReceipt({ run_id: 'run-a' })] }, { ts: 3000 }], [sentRow('row-1', 'run-a', 'Shared plan'), sameIdOtherRun], 'chat')
  assert.deepEqual(result.tools.get('tool').map(item => item.message_id), ['row-1'])
  assert.deepEqual(result.slots.get(1).map(item => item.message_id), ['row-2'])
})
test('a receipt never takes the same send id from another run when its own row is not loaded', () => {
  const result = projectPeerTimeline([{ ts: 1000, blocks: [statusReceipt({ run_id: 'run-a' })] }, { ts: 3000 }], [sentRow('row-2', 'run-b', 'an agent of the owner')], 'chat')
  assert.equal(result.tools.has('tool'), false)
  assert.deepEqual(result.slots.get(1).map(item => item.message_id), ['row-2'])
})
test('an older receipt with a send id joins its renamed rows only when one run sent them', () => {
  const renamed = projectPeerTimeline([{ ts: 1000, blocks: [statusReceipt()] }, { ts: 3000 }], [sentRow('row-1', 'run-a', 'Shared plan')], 'chat')
  assert.deepEqual(renamed.tools.get('tool').map(item => item.message_id), ['row-1'])
  assert.equal(renamed.slots.size, 0)
  // Two runs used the same send id within the segment: neither row is its own.
  const ambiguous = projectPeerTimeline([{ ts: 1000, blocks: [statusReceipt()] }, { ts: 3000 }], [sentRow('row-1', 'run-a', 'Shared plan'), sentRow('row-2', 'run-b', 'Shared plan')], 'chat')
  assert.equal(ambiguous.tools.has('tool'), false)
  assert.deepEqual(ambiguous.slots.get(1).map(item => item.message_id), ['row-1', 'row-2'])
})
test('same body to another recipient or in another turn is not swallowed', () => {
  const sent = note('sent', 1500, { sender_chat_id: 'chat', recipient_name: 'Different agent' })
  const tool = { tool_use_id: 'tool', peer_message: { status: 'sent', body: sent.body, peers: ['Other agent'] } }
  const result = projectPeerTimeline([{ ts: 1000, blocks: [tool] }, { ts: 3000 }], [sent], 'chat')
  assert.equal(result.tools.size, 0)
  assert.equal(result.slots.get(1).length, 1)
})
test('old unseen history stays outside the loaded transcript and malformed dates do not create rows', () => {
  const result = projectPeerTimeline([{ ts: 2000 }], [note('old', 1000), note('bad', 'bad'), note('tail', 3000)], 'chat')
  assert.deepEqual([...result.slots.values()].flat().map(m => m.id), ['tail'])
})
test('received direction and full body are preserved, including markup as plain text', () => {
  const body = '<script>not executable</script>\n' + 'x'.repeat(3900)
  const tool = peerRecordTool(note('one', 1500, { body }), 'chat')
  assert.equal(tool.peer_message.direction, 'read')
  assert.equal(tool.peer_message.notes[0].body, body)
  assert.equal(peerTime('2026-09-08T12:00:00'), Date.parse('2026-09-08T12:00:00Z'))
})

test('a retained carrier excerpt is never presented as a full message', () => {
  const tool = peerRecordTool(note('old', 1500, { truncated: true }), 'chat')
  assert.equal(tool.peer_message.notes[0].body_truncated, true)
})

test('incoming notes join surrounding tools without modifying saved conversation', async () => {
  const { foldPeerActivity } = await import('../peerTimeline.js')
  const messages = [{ role: 'assistant', ts: 1000, blocks: [{ type: 'tool', tool: 'Bash' }] }, { role: 'assistant', ts: 3000, blocks: [{ type: 'text', content: 'Answer' }] }]
  const projection = foldPeerActivity(messages, projectPeerTimeline(messages, [note('incoming', 2000)], 'chat'), 'chat')
  assert.equal(projection.slots.size, 0)
  assert.equal(projection.messages[0].blocks.length, 2)
  assert.equal(messages[0].blocks.length, 1)
  assert.equal(projection.tools.get('peer-incoming')[0].id, 'incoming')
})
test('prose remains a boundary for grouped incoming notes', async () => {
  const { foldPeerActivity } = await import('../peerTimeline.js')
  const messages = [{ role: 'assistant', ts: 1000, blocks: [{ type: 'text', content: 'Before' }] }, { role: 'user', ts: 3000 }]
  assert.equal(foldPeerActivity(messages, projectPeerTimeline(messages, [note('incoming', 2000)], 'chat'), 'chat').slots.size, 1)
})

test('consecutive hidden deliveries keep their order when joining the same tool stretch', async () => {
  const { foldPeerActivity } = await import('../peerTimeline.js')
  const first = note('first', 2000), second = note('second', 2100)
  const messages = [{ role: 'assistant', ts: 1000, blocks: [{ type: 'text', content: 'Intro' }] }, carrier([first]), carrier([second], { ts: 2100 }), { role: 'assistant', ts: 3000, blocks: [{ type: 'tool', tool: 'Bash' }] }]
  const folded = foldPeerActivity(messages, projectPeerTimeline(messages, [first, second], 'chat'), 'chat')
  assert.deepEqual(folded.messages[3].blocks.slice(0, 2).map(block => block.tool_use_id), ['peer-first', 'peer-second'])
})

test('an active mirror absorbs incoming activity so it shares the live tool stretch', async () => {
  const { foldPeerActivity } = await import('../peerTimeline.js')
  const messages = [{ role: 'assistant', ts: 1000, blocks: [{ type: 'tool', tool: 'Bash' }] }]
  const folded = foldPeerActivity(messages, projectPeerTimeline(messages, [note('live', 2000)], 'chat'), 'chat')
  assert.equal(folded.slots.size, 0)
  assert.equal(folded.messages[0].blocks.length, 2)
  assert.equal(folded.messages[0].blocks[1].tool_use_id, 'peer-live')
})

test('projected peer rows join a newer live payload once without replacing it', () => {
  const bash = { type: 'tool', tool: 'Bash', tool_use_id: 'bash' }
  const later = { type: 'thinking', thinking_id: 'later' }
  const peer = { type: 'tool', tool: 'PeerMessage', tool_use_id: 'peer-note' }
  assert.deepEqual(
    mergeProjectedActivity([bash, later], [peer, bash], [bash]),
    // Live blocks keep their stored coordinate past the prepended peer row.
    [peer, { ...bash, raw_index: 0 }, { ...later, raw_index: 1 }],
  )
  assert.deepEqual(
    mergeProjectedActivity([peer, bash, later], [peer, bash], [bash]),
    [peer, bash, later],
  )
})

test('an empty activity read keeps the no-activity identity so it is not a transcript change', () => {
  const unloaded = activityEventsFromPages(undefined)
  assert.deepEqual(unloaded, [])
  assert.equal(activityEventsFromPages([{ events: [], next_before: null }]), unloaded)
  const one = note('one', 1500)
  assert.deepEqual(activityEventsFromPages([{ events: [one] }, { events: [one] }]), [one])
})

test('projecting the same history again returns the same timeline', () => {
  const input = [{ id: 'q', role: 'user', ts: 1000 }, carrier([note('one', 1500)]), { id: 'a', role: 'assistant', ts: 3000 }]
  const events = []
  const project = rows => ({ messages: rows, ...projectPeerTimeline(rows, events, 'chat'), activityEvents: events })
  const before = project(input)
  assert.equal(keepUnchangedTimeline(null, before), before)
  assert.equal(keepUnchangedTimeline(before, project(input)), before)

  const grown = keepUnchangedTimeline(before, project([...input, { id: 'q2', role: 'user', ts: 4000 }]))
  assert.equal(grown.messages.length, 4)
  assert.equal(grown.slots.get(1), before.slots.get(1), 'the note beside an unchanged reply keeps its object')

  const refreshed = keepUnchangedTimeline(before, { ...project(input), activityEvents: [] })
  assert.notEqual(refreshed, before, 'a new activity page is still announced to the scroll handover')
  assert.equal(refreshed.slots, before.slots)
})
