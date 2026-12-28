/* Recovery history is grouped without rewriting events or crossing conversation. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { combineRecoveryHistory, supersedeResumedPauseBlocks } from '../chatRuntimeState.js'
import { projectChatActivity } from '../chatActivity.js'
import { foldPeerActivity } from '../peerTimeline.js'

const pause = (kind = 'usage_limit', extra = {}) => ({ role: 'assistant', blocks: [
  { type: 'error', resumable: true, pause: { kind }, ...extra },
] })
const resume = (reason = 'manual', ts = 200) => ({ role: 'assistant', continuation_reason: reason, ts, blocks: [] })
const project = (rows, timeline = {}) => combineRecoveryHistory({
  ...timeline, messages: supersedeResumedPauseBlocks(rows),
})
const display = (rows, timeline) => project(rows, timeline).messages

test('settled pause and resume become one notice, preserving cause and truthful times', () => {
  // The detail read and stream promotion stamp the paused run's end on its row.
  const rows = [{ ...pause('restart'), ts: 1, restart_paused_ts: 100, run_ended_ts: 200 }, resume()]
  const saved = structuredClone(rows)
  const grouped = display(rows)
  assert.equal(grouped[0].hidden, true)
  assert.deepEqual(grouped[1].recovery_events.map(e => [e.type, e.ts]), [['pause', 100], ['resume', 200]])
  assert.equal(grouped[1].recovery_events[0].source.pause.kind, 'restart')
  assert.deepEqual(rows, saved)
  assert.equal(display([{ ...pause(), ts: 1 }, resume()])[1].recovery_events[0].ts, undefined,
    'an answer start is not a pause timestamp')
})

test('a recompute over the same rows reuses the combined resume row', () => {
  const rows = [pause(), resume()]
  assert.equal(display(rows)[1], display(rows)[1])
})

test('peer notes and helper results between pause and resume stay between them', () => {
  const note = [{ id: 'n', type: 'peer_message' }]
  const carrier = { role: 'user', hidden: true, kind: 'delegation_result', blocks: [] }
  for (const [rows, timeline] of [
    // Arrived during the pause: drawn just before the resume row.
    [[pause(), resume()], { slots: new Map([[1, note]]) }],
    // Positioned on the pause row itself, which must stay drawn.
    [[{ ...pause(), id: 'paused' }, resume()], { positions: new Map([['paused', note]]) }],
    // Drawn on a hidden carrier row between them.
    [[pause(), carrier, resume()], { slots: new Map([[1, note]]) }],
  ]) {
    const grouped = display(rows, timeline)
    assert.notEqual(grouped[0].hidden, true)
    assert.equal(grouped[0].blocks.at(-1).type, 'pause_record')
    assert.equal(grouped.at(-1).recovery_events, undefined)
  }
  const grouped = display([pause(), carrier, resume()])
  assert.equal(grouped[0].hidden, true, 'an empty hidden carrier is no boundary')
})

const restartPaused = { ...pause('restart', { raw_index: 4 }), id: 'paused', restart_paused_ts: 100 }
const interrupted = {
  id: 'helper', type: 'helper_result', status: 'interrupted',
  started_at: new Date(75).toISOString(),
  restart_interrupted_at: new Date(150).toISOString(),
  display_position: { assistant_message_id: 'paused', block_index: 4 },
}

test('a helper launched at the park boundary moves into the restart card exactly once', () => {
  const rows = [restartPaused, resume('restart')]
  const positions = new Map([['paused', [interrupted]]])
  const combined = project(rows, { positions })
  assert.equal(combined.messages[0].hidden, true)
  assert.deepEqual(combined.messages[1].recovery_events.map(e => [e.type, e.ts]), [
    ['pause', 100], ['helper', 150], ['resume', 200],
  ])
  assert.equal(combined.messages[1].recovery_events[1].source, interrupted)
  assert.equal(combined.positions.has('paused'), false)
  assert.deepEqual(positions.get('paused'), [interrupted], 'the timeline source stays intact')
})

test('a recompute with a helper in the card reuses the combined resume row', () => {
  const rows = [restartPaused, { ...resume('restart'), id: 'resumed' }]
  const event = { ...interrupted, created_at: new Date(75).toISOString() }
  // Each recompute projects the activity again, as the timeline does while a reply streams.
  const recompute = () => project(rows, projectChatActivity(rows, [event], 'chat')).messages[1]
  const first = recompute()
  assert.deepEqual(first.recovery_events.map(e => e.type), ['pause', 'helper', 'resume'])
  assert.equal(recompute(), first)
})

test('a helper the same drain parked just before its parent still joins the card', () => {
  const early = { ...interrupted, restart_interrupted_at: new Date(99).toISOString() }
  const combined = project([restartPaused, resume('restart')], { positions: new Map([['paused', [early]]]) })
  assert.deepEqual(combined.messages[1].recovery_events.map(e => [e.type, e.ts]), [
    ['pause', 100], ['helper', 99], ['resume', 200],
  ])
})

test('a restart pause without its own park time shows when the run ended', () => {
  const paused = { ...restartPaused, restart_paused_ts: undefined, run_ended_ts: 120 }
  const combined = project([paused, resume('restart')])
  assert.deepEqual(combined.messages[1].recovery_events.map(e => [e.type, e.ts]), [
    ['pause', 120], ['resume', 200],
  ])
})

test('only helpers that were active at this restart can join its resume card', () => {
  for (const note of [
    { ...interrupted, restart_interrupted_at: undefined },
    { ...interrupted, restart_interrupted_at: new Date(210).toISOString() },
    { ...interrupted, started_at: new Date(110).toISOString() },
    { ...interrupted, display_position: { block_index: 3 } },
    { ...interrupted, status: 'completed' },
  ]) {
    const positions = new Map([['paused', [note]]])
    const combined = project([restartPaused, resume('restart')], { positions })
    assert.equal(combined.messages[0].blocks.at(-1).type, 'pause_record')
    assert.equal(combined.messages[1].recovery_events, undefined)
    assert.equal(combined.positions, positions)
  }
  for (const [paused, resumed] of [
    [{ ...restartPaused, restart_paused_ts: undefined, run_ended_ts: 100 }, resume('restart')],
    [restartPaused, resume('manual')],
  ]) {
    assert.equal(display([paused, resumed], { slots: new Map([[1, [interrupted]]]) })[1].recovery_events, undefined)
  }
})

test('a linked helper never lets recovery cross a peer note', () => {
  const rows = [restartPaused, resume('restart')]
  const linked = project(rows, { slots: new Map([[1, [interrupted]]]) })
  assert.equal(linked.slots.has(1), false)
  assert.equal(linked.messages[1].recovery_events[1].source, interrupted)

  const slots = new Map([[1, [interrupted, { type: 'peer_message' }]]])
  const combined = project(rows, { slots })
  assert.equal(combined.slots, slots)
  assert.equal(combined.messages[1].recovery_events, undefined)
})

test('a pause-only row never falls back to its legacy content', () => {
  const grouped = display([{ ...pause(), content: 'Paused for a platform update' }, resume()])
  assert.equal(grouped[0].hidden, true)
})

test('a resumed answer that paused at once keeps its own notice without recorded history', () => {
  const resumed = { ...pause(), continuation_reason: 'goal_handoff', ts: 150 }
  const grouped = display([{ role: 'user', content: 'Go' }, resumed, resume()])
  assert.notEqual(grouped[1].hidden, true)
  assert.equal(grouped[2].recovery_events, undefined)
})

test('a Goal and prose before the pause stay in place while the pause joins its resume', () => {
  const row = pause()
  row.blocks.unshift({ type: 'text', content: 'Done' }, { type: 'goal_history', summary: { id: 'goal' } })
  const grouped = display([row, resume()])
  assert.equal(grouped[0].hidden, undefined)
  assert.deepEqual(grouped[0].blocks, row.blocks.slice(0, -1))
  assert.equal(grouped[1].recovery_events.length, 2)
})

test('consecutive distinct interruptions preserve every deliberate transition in one group', () => {
  const retry = { ...resume(), blocks: pause('restart').blocks }
  const grouped = display([pause(), retry, resume('restart', 300)])
  assert.equal(grouped[0].hidden, true)
  assert.equal(grouped[1].hidden, true)
  assert.deepEqual(grouped[2].recovery_events.map(e => e.type), ['pause', 'resume', 'pause', 'resume'])
  assert.deepEqual(grouped[2].recovery_events.filter(e => e.type === 'resume').map(e => e.reason), ['manual', 'restart'])
})

test('conversation, tool work, questions and outcomes prevent unrelated history from merging', () => {
  for (const block of [{ type: 'text', content: 'Work' }, { type: 'tool', name: 'read' }, { type: 'question' }, { type: 'goal_history' }]) {
    const retry = { ...resume(), blocks: [block, ...pause('restart').blocks] }
    const grouped = display([pause(), retry, resume('restart')])
    assert.notEqual(grouped[1].hidden, true)
    assert.equal(grouped[1].recovery_events.length, 2)
    assert.equal(grouped[2].recovery_events.length, 2)
  }
  const rows = [pause(), { role: 'user', content: 'Other request' }, resume()]
  assert.equal(display(rows)[2].recovery_events, undefined)
})

test('unresolved pauses keep their recovery controls and untouched identity', () => {
  const rows = [pause()]
  assert.equal(display(rows), rows)
})

test('activity drawn before the pause on a kept row stays there and never blocks the card', () => {
  const paused = {
    ...pause('restart', { raw_index: 4 }), id: 'paused', restart_paused_ts: 100,
  }
  paused.blocks.unshift({ type: 'text', content: 'Working' })
  const earlier = {
    id: 'earlier', type: 'peer_message',
    display_position: { assistant_message_id: 'paused', block_index: 1 },
  }
  for (const notes of [[earlier], [earlier, interrupted]]) {
    const positions = new Map([['paused', notes]])
    const combined = project([paused, resume('restart')], { positions })
    assert.notEqual(combined.messages[0].hidden, true)
    assert.deepEqual(combined.messages[0].blocks, [{ type: 'text', content: 'Working' }])
    assert.deepEqual(combined.messages[1].recovery_events.map(e => e.type),
      notes.length > 1 ? ['pause', 'helper', 'resume'] : ['pause', 'resume'])
    assert.deepEqual(combined.positions.get('paused'), [earlier])
    assert.equal(positions.get('paused'), notes, 'the timeline source stays intact')
  }
  // A row that hides keeps nothing, so earlier activity still holds it open.
  const bare = { ...restartPaused }
  const positions = new Map([['paused', [earlier, interrupted]]])
  const combined = project([bare, resume('restart')], { positions })
  assert.equal(combined.messages[1].recovery_events, undefined)
  assert.equal(combined.positions, positions)
})

// Recovery grouping around the ordinary fold, as the peer timeline applies it.
const foldInto = (rows, timeline = {}) => combineRecoveryHistory(
  { ...timeline, messages: supersedeResumedPauseBlocks(rows) },
  projected => foldPeerActivity(projected.messages, projected, 'chat'),
)
const toolResume = () => ({
  ...resume('restart'), id: 'resumed', blocks: [{ type: 'tool', tool: 'Bash', tool_use_id: 'tool-1' }],
})
const peer = { id: 'peer-note', type: 'peer_message', body: 'Unrelated' }

test('a peer note before a resumed tool stretch folds into it and the pause still joins the header', () => {
  const combined = foldInto([restartPaused, toolResume()], { slots: new Map([[1, [peer]]]) })
  assert.equal(combined.messages[0].hidden, true)
  assert.deepEqual(combined.messages[1].recovery_events.map(e => e.type), ['pause', 'resume'])
  assert.equal(combined.messages[1].blocks[0].tool, 'PeerMessage')
  assert.equal(combined.slots.size, 0)
})

test('a peer note before a pause-only row keeps its slot ahead of the recovery notice', () => {
  const earlier = { role: 'assistant', id: 'earlier', blocks: [{ type: 'text', content: 'Working' }] }
  const combined = foldInto([earlier, restartPaused, toolResume()], { slots: new Map([[1, [peer]]]) })
  assert.equal(combined.messages[1].hidden, true)
  assert.deepEqual(combined.messages[2].recovery_events.map(e => e.type), ['pause', 'resume'])
  assert.ok(!combined.messages[2].blocks.some(block => block.tool === 'PeerMessage'))
  assert.deepEqual([...combined.slots], [[1, [peer]]])
})

test('an interrupted helper joins the restart card while a peer note beside it folds as before', () => {
  const combined = foldInto([restartPaused, toolResume()], { slots: new Map([[1, [peer, interrupted]]]) })
  assert.equal(combined.messages[0].hidden, true)
  assert.deepEqual(combined.messages[1].recovery_events.map(e => e.type), ['pause', 'helper', 'resume'])
  assert.deepEqual(combined.messages[1].blocks.map(block => block.tool || block.type), ['PeerMessage', 'Bash'])
  assert.equal(combined.slots.size, 0)
})

test('a helper whose pause cannot join its resume folds like any other activity', () => {
  // An unrelated note drawn after the pause keeps the pause card in place.
  const after = { ...peer, display_position: { assistant_message_id: 'paused', block_index: 4 } }
  const rows = [restartPaused, toolResume()]
  const positioned = foldInto(rows, { positions: new Map([['paused', [interrupted, after]]]) })
  assert.equal(positioned.messages[1].recovery_events, undefined)
  assert.deepEqual(positioned.positions.get('paused'), [interrupted, after], 'the helper stays where it was drawn')
  const slotted = foldInto(rows, {
    positions: new Map([['paused', [after]]]), slots: new Map([[1, [interrupted]]]),
  })
  assert.equal(slotted.messages[1].recovery_events, undefined)
  assert.equal(slotted.messages[1].blocks[0], interrupted, 'it leads the tool stretch as it did before grouping')
  assert.equal(slotted.slots.size, 0)
})

test('a helper parked at startup joins the card by its original park, not the later sweep', () => {
  // The parent drained cleanly at 100 and resumed at 200; the helper was
  // parked at startup (observed at 120) and only marked interrupted at 250.
  const rows = [restartPaused, resume('restart')]
  const swept = { ...interrupted, restart_interrupted_at: new Date(250).toISOString() }
  assert.equal(project(rows, { positions: new Map([['paused', [swept]]]) }).messages[1].recovery_events, undefined)
  const parked = { ...interrupted, restart_interrupted_at: new Date(120).toISOString() }
  const combined = project(rows, { positions: new Map([['paused', [parked]]]) })
  assert.deepEqual(combined.messages[1].recovery_events.map(e => [e.type, e.ts]), [
    ['pause', 100], ['helper', 120], ['resume', 200],
  ])
})
