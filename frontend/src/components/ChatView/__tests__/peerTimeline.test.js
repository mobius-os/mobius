import test from 'node:test'
import assert from 'node:assert/strict'
import {
  activityEventsFromPages,
  carrierMessages,
  keepUnchangedTimeline,
  peerRecordTool,
  peerTime,
  projectPeerTimeline,
} from '../peerTimeline.js'
const note = (id, ts, extras = {}) => ({ id, created_at: ts, sender_chat_id: 'peer', recipient_chat_id: 'chat', sender_name: 'Other agent', body: 'A decision-changing note', kind: 'finding', ...extras })
const carrier = (notes, extras = {}) => ({ role: 'user', hidden: true, kind: 'peer_message', ts: 2000, steered: true, content: `<agent_coordination>\n${JSON.stringify({ messages: notes })}\n</agent_coordination>`, ...extras })

// A reply, as the transcript holds it; `end` is when its run ended.
const reply = (id, ts, end, extras = {}) => ({ role: 'assistant', id, ts, ...(end ? { run_ended_ts: end } : {}), ...extras })
const before = reply('before', 1000, 1100), after = reply('after', 3000)
const at = (result, id) => result.positions.get(id)

test('only typed hidden carriers can become incoming mail, never owner text', () => {
  const msg = carrier([note('one', 1500)])
  assert.equal(carrierMessages(msg).length, 1)
  assert.deepEqual(carrierMessages({ ...msg, hidden: false }), [])
  assert.deepEqual(carrierMessages({ ...msg, kind: 'continuation' }), [])
  assert.deepEqual(carrierMessages({ ...msg, content: '<agent_coordination>{bad}</agent_coordination>' }), [])
})
test('steered notes retain their exact boundary even after mailbox retention', () => {
  const input = [before, carrier([note('one', 1500)]), after]
  const result = projectPeerTimeline(input, [], 'chat')
  assert.equal(at(result, 'after')[0].observedDelivery, 'during_work')
  assert.equal(input[1].hidden, true)
})
test('mailbox and hidden carrier are one row; delivery evidence wins over requested delivery', () => {
  const msg = note('one', 1500, { delivery: 'next_turn' })
  const result = projectPeerTimeline([before, carrier([msg]), after], [msg, msg], 'chat')
  assert.equal(at(result, 'after').length, 1)
  assert.equal(at(result, 'after')[0].observedDelivery, 'during_work')
})
test('mail that arrived between replies shows at the start of the reply that received it', () => {
  const quiet = note('quiet', 2500, { delivery: 'next_turn' })
  const [shown] = at(projectPeerTimeline([before, after], [quiet], 'chat'), 'after')
  assert.deepEqual(shown.display_position, { assistant_message_id: 'after', block_index: 0 })
  assert.equal(shown.observedDelivery, undefined, 'no invented model read receipt')
  assert.equal(shown.delivery, 'next_turn')
})
test('mail for an idle chat waits for the turn that receives it, so it never moves the conversation', () => {
  const idle = projectPeerTimeline([before], [note('quiet', 2500)], 'chat')
  assert.equal(idle.positions.size, 0)
  // The turn starts: the note belongs to its reply before that reply is in the
  // transcript, once it is, and after it ends.
  for (const [messages, live] of [
    [[before], 'run'], [[before, reply('run', 2400)], 'run'], [[before, reply('run', 2400, 4000)], null],
    [[before, reply('run', 2400, 4000), reply('next', 5000)], 'next'],
  ]) {
    const { positions } = projectPeerTimeline(messages, [note('quiet', 2500)], 'chat', [], live)
    assert.deepEqual([...positions.keys()], ['run'])
    assert.equal(positions.get('run')[0].display_position.block_index, 0)
  }
})
test('a stale id of the reply that just ended does not take new mail', () => {
  assert.equal(projectPeerTimeline([before], [note('quiet', 2500)], 'chat', [], 'before').positions.size, 0)
})
test('mail keeps its part of a steered reply when the run ends', () => {
  const steer = { role: 'user', ts: 3000, steered: true, content: 'Also this' }
  const mail = [note('early', 1500), note('late', 3600)]
  const places = (messages, live) => {
    const result = projectPeerTimeline(messages, mail, 'chat', [], live)
    return [...result.positions].map(([id, notes]) => [id, notes.map(item => item.id)])
  }
  const parts = end => [reply('run', 1000, end), steer, reply('run:assistant:1', 3500, end)]
  const expected = [['run', ['early']], ['run:assistant:1', ['late']]]
  assert.deepEqual(places([reply('run', 1000), steer], 'run:assistant:1'), expected, 'before the second part is stored')
  assert.deepEqual(places(parts(), 'run:assistant:1'), expected, 'while the second part runs')
  assert.deepEqual(places(parts(9000), null), expected, 'after the run ends')
})
test('existing outgoing tool receipt gets metadata rather than a duplicate timeline row', () => {
  const sent = note('sent', 1500, { sender_chat_id: 'chat', recipient_chat_id: 'peer', recipient_name: 'Other agent' })
  const tool = { tool_use_id: 'tool', peer_message: { status: 'sent', body: sent.body, count: 1, peers: ['Other agent'] } }
  const result = projectPeerTimeline([{ ...before, blocks: [tool] }, after], [sent], 'chat')
  assert.equal(result.tools.get('tool')[0].id, 'sent')
  assert.equal(result.positions.size, 0)
})
test('active tool receipts also deduplicate before the durable mirror catches up', () => {
  const sent = note('sent', 1500, { sender_chat_id: 'chat', recipient_name: 'Other agent' })
  const tool = { tool_use_id: 'live', peer_message: { status: 'sent', body: sent.body, count: 1 } }
  const result = projectPeerTimeline([before], [sent], 'chat', [tool])
  assert.equal(result.tools.get('live')[0].id, 'sent')
  assert.equal(result.positions.size, 0)
})
test('a receipt joins every stored row of its send by send id, whatever the bodies', () => {
  const rows = ['a', 'b', 'c'].map(id => note(id, 1500, { send_id: 'send-1', sender_chat_id: 'chat', recipient_chat_id: id, recipient_name: `Agent ${id}`, body: 'Head of a long note   ' }))
  const other = note('other', 1500, { send_id: 'send-2', sender_chat_id: 'chat', body: 'Head of a long note…' })
  const tool = { tool_use_id: 'tool', peer_message: { status: 'sent', body: 'Head of a long note…', count: 3, peers: ['Agent a'], send_id: 'send-1' } }
  const result = projectPeerTimeline([{ ...before, blocks: [tool] }, after], [...rows, other], 'chat')
  assert.deepEqual(result.tools.get('tool').map(row => row.id), ['a', 'b', 'c'])
  assert.equal(at(result, 'after')[0].id, 'other')
})
test('the same agent-chosen send id in two runs joins each card to its own rows', () => {
  const sent = (id, ts, body) => note(id, ts, { send_id: 'status', sender_chat_id: 'chat', recipient_chat_id: 'peer', recipient_name: 'Other agent', body })
  const first = { tool_use_id: 'first', peer_message: { status: 'sent', body: 'Run one', count: 1, peers: ['Other agent'], send_id: 'status' } }
  const second = { tool_use_id: 'second', peer_message: { status: 'sent', body: 'Run two', count: 1, peers: ['Other agent'], send_id: 'status' } }
  const messages = [{ ...before, blocks: [first] }, { ...after, blocks: [second] }, reply('last', 5000)]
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
  const result = projectPeerTimeline([{ ...before, blocks: [statusReceipt({ run_id: 'run-a' })] }, after], [sentRow('row-1', 'run-a', 'Shared plan'), sameIdOtherRun], 'chat')
  assert.deepEqual(result.tools.get('tool').map(item => item.message_id), ['row-1'])
  assert.deepEqual(at(result, 'after').map(item => item.message_id), ['row-2'])
})
test('a receipt never takes the same send id from another run when its own row is not loaded', () => {
  const result = projectPeerTimeline([{ ...before, blocks: [statusReceipt({ run_id: 'run-a' })] }, after], [sentRow('row-2', 'run-b', 'an agent of the owner')], 'chat')
  assert.equal(result.tools.has('tool'), false)
  assert.deepEqual(at(result, 'after').map(item => item.message_id), ['row-2'])
})
test('an older receipt with a send id joins its renamed rows only when one run sent them', () => {
  const renamed = projectPeerTimeline([{ ...before, blocks: [statusReceipt()] }, after], [sentRow('row-1', 'run-a', 'Shared plan')], 'chat')
  assert.deepEqual(renamed.tools.get('tool').map(item => item.message_id), ['row-1'])
  assert.equal(renamed.positions.size, 0)
  // Two runs used the same send id within the segment: neither row is its own.
  const ambiguous = projectPeerTimeline([{ ...before, blocks: [statusReceipt()] }, after], [sentRow('row-1', 'run-a', 'Shared plan'), sentRow('row-2', 'run-b', 'Shared plan')], 'chat')
  assert.equal(ambiguous.tools.has('tool'), false)
  assert.deepEqual(at(ambiguous, 'after').map(item => item.message_id), ['row-1', 'row-2'])
})
test('same body to another recipient or in another turn is not swallowed', () => {
  const sent = note('sent', 1500, { sender_chat_id: 'chat', recipient_name: 'Different agent' })
  const tool = { tool_use_id: 'tool', peer_message: { status: 'sent', body: sent.body, peers: ['Other agent'] } }
  const result = projectPeerTimeline([{ ...before, blocks: [tool] }, after], [sent], 'chat')
  assert.equal(result.tools.has('tool'), false)
  assert.equal(at(result, 'after').length, 1)
})
test('old unseen history stays outside the loaded transcript and malformed dates do not create rows', () => {
  const result = projectPeerTimeline([reply('first', 2000, 2100), reply('second', 4000)], [note('old', 1000), note('bad', 'bad'), note('tail', 3000)], 'chat')
  assert.deepEqual([...result.positions.values()].flat().map(m => m.id), ['tail'])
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

test('consecutive hidden deliveries keep their arrival order, and the saved conversation stays as it was', () => {
  const first = note('first', 2000), second = note('second', 2100)
  const messages = [before, carrier([first]), carrier([second], { ts: 2100 }), { ...after, blocks: [{ type: 'tool', tool: 'Bash' }] }]
  const result = projectPeerTimeline(messages, [second, first], 'chat')
  assert.deepEqual(at(result, 'after').map(item => item.id), ['first', 'second'])
  assert.equal(result.tools.get('peer-first')[0].id, 'first')
  assert.equal(messages[3].blocks.length, 1)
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
  assert.equal(grown.positions.get('a'), before.positions.get('a'), 'the note in an unchanged reply keeps its object')

  const refreshed = keepUnchangedTimeline(before, { ...project(input), activityEvents: [] })
  assert.notEqual(refreshed, before, 'a new activity page is still announced to the scroll handover')
  assert.equal(refreshed.positions, before.positions)
})
