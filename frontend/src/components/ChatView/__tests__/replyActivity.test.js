/* Continuous reply activity uses selected live data without losing source identities. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { presentAssistantActivity, assistantReplyGroups } from '../assistantReplies.js'
import { mergeAdjacentCompactActivityEntries, insertPositionedActivity } from '../activityPosition.js'
const tool = (id, status = 'done') => ({ type: 'tool', tool: 'Bash', tool_use_id: id, status })
const row = (n, blocks, extra = {}) => ({ key: `key-${n}`, index: n,
  notes: [], message: { role: 'assistant', id: `run:assistant:${n + 1}`, blocks, content: '', ...extra } })

test('selected live tools extend the original stretch and leave the active source anchor intact', () => {
  const before = [row(0, [tool('a'), tool('b')]), row(1, [tool('c', 'running')])]
  const snapshot = JSON.stringify(before)
  const { rows } = presentAssistantActivity(before, { activeIndex: 1 })
  assert.deepEqual(rows[0].message.blocks.map(b => b.tool_use_id), ['a', 'b', 'c'])
  assert.equal(rows[0].message.blocks.at(-1).reply_activity_live, true)
  assert.equal(rows[1].key, 'key-1')
  assert.equal(rows[1].message.hidden, undefined)
  assert.deepEqual(rows[1].message.blocks, [])
  assert.equal(rows[1].message.content, '')
  assert.equal(JSON.stringify(before), snapshot)
})

test('prose, question and outcome metadata keep their real boundaries and live ownership', () => {
  for (const boundary of [{ type: 'text', content: 'Explanation' }, { type: 'question', question_id: 'q' }]) {
    const { rows } = presentAssistantActivity([row(0, [tool('a')]), row(1, [tool('b'), boundary])], { activeIndex: 1 })
    assert.equal(rows[0].message.blocks.some(b => b.reply_activity_live), false)
    assert.deepEqual(rows[1].message.blocks.map(b => b.type), [boundary.type])
  }
  for (const extra of [{ continuation_reason: 'resume' }, { wait_summaries: [{ id: 'w', woke_answer: true }] }]) {
    const { rows } = presentAssistantActivity([row(0, [tool('a')]), row(1, [tool('b')], extra)], { activeIndex: 1 })
    assert.equal(rows[0].message.blocks.length, 1)
  }
})

test('moved timeline notes retain original coordinates including the active tail boundary', () => {
  const before = [row(0, [tool('a')]), row(1, [tool('b')])]
  const note = { id: 'peer', display_position: { assistant_message_id: before[1].message.id, block_index: 1 } }
  const { positions } = presentAssistantActivity(before, { activeIndex: 1, positions: new Map([[before[1].message.id, [note]]]) })
  assert.equal(positions.get(before[0].message.id)[0].display_position.source_message_id, before[1].message.id)
  assert.equal(positions.has(before[1].message.id), false)
})

test('a compact saved stretch keeps its mount key and detail range while raw live tools append', () => {
  const saved = { type: 'activity', activity_id: 'saved-activity', message_index: 4, start: 0, end: 8,
    entries: [{ idx: 0, item: tool('a') }], tool_count: 8 }
  const entries = [saved, { ...tool('b', 'running'), reply_activity_live: true }].map((item, idx) => ({ item, idx }))
  const combined = mergeAdjacentCompactActivityEntries(entries)[0].item
  assert.equal(combined.activity_id, saved.activity_id)
  assert.equal(combined.reply_activity_live, true)
  assert.deepEqual(combined.detail_segments[0].detail_ref, { message_index: 4, start: 0, end: 8 })
  const grown = mergeAdjacentCompactActivityEntries([...entries, { idx: 2, item: tool('c') }])[0].item
  assert.equal(grown.activity_id, saved.activity_id)
})

test('Goal-root helper delivery connects the same physical reply, never a different run or foreign peer', () => {
  const before = row(0, [tool('a')]).message
  const after = row(1, [tool('b')]).message
  const helper = { role: 'user', hidden: true, steered: true, kind: 'delegation_result', source_work_id: 'logical-goal' }
  assert.equal(assistantReplyGroups([before, helper, after]).get(0).rows.length, 2)
  assert.equal(assistantReplyGroups([before, { ...helper, kind: 'peer_message' }, after]).get(0).rows.length, 1)
  assert.equal(assistantReplyGroups([before, helper, { ...after, id: 'different:assistant:2' }]).get(0).rows.length, 1)
})

test('an undelivered wait outcome stays after the continuing activity, not before it', () => {
  const before = [row(0, [tool('a')]), row(1, [tool('b')], { wait_summaries: [{ status: 'met', woke_answer: false }] })]
  const { rows } = presentAssistantActivity(before, { activeIndex: 1 })
  assert.equal(rows[0].message.blocks.length, 2)
  assert.equal(rows[1].message.wait_summaries[0].woke_answer, false)
})

test('mail at a joined row\'s start never shifts the recorded boundary of another note there', () => {
  const a = row(0, [tool('a')]), b = row(1, [tool('b'), tool('c')])
  const at = (id, block_index) => ({ id, sender_name: id, display_position: { assistant_message_id: b.message.id, block_index } })
  const { rows, positions } = presentAssistantActivity([a, b], {
    activeIndex: 1, positions: new Map([[b.message.id, [at('before', 0), at('inside', 1)]]]),
  })
  const entries = rows[0].message.blocks.map((item, idx) => ({ item, idx }))
  const shown = insertPositionedActivity(entries, positions.get(a.message.id), a.message.blocks, 'chat')
  assert.deepEqual(shown.map(e => e.item.tool_use_id), ['a', 'peer-before', 'b', 'peer-inside', 'c'])
})

test('the first legacy thinking disclosure keeps its ordinal when compact activity grows', () => {
  const thinking = { idx: 0, item: { type: 'thinking', content: 'Inspecting' } }
  const saved = { type: 'activity', activity_id: 'saved', entries: [thinking], message_index: 1, start: 0, end: 1 }
  const combined = mergeAdjacentCompactActivityEntries([{ idx: 0, item: saved }, { idx: 1, item: tool('b') }])[0].item
  assert.equal(combined.entries[0].idx, thinking.idx)
})

test('a delivered wait before the first fragment does not split its continuing tools', () => {
  const before = [row(0, [tool('a')], { wait_summaries: [{ status: 'met', woke_answer: true }] }), row(1, [tool('b')])]
  const { rows } = presentAssistantActivity(before)
  assert.deepEqual(rows[0].message.blocks.map(b => b.tool_use_id), ['a', 'b'])
  assert.deepEqual(rows[1].message.blocks, [])
  assert.deepEqual(rows[0].message.wait_summaries, before[0].message.wait_summaries)
})

test('an absorbed middle fragment keeps following tools after its trailing outcome', () => {
  for (const outcome of [{ goal_summaries: [{ id: 'goal' }] },
    { wait_summaries: [{ status: 'cancelled' }] },
    { wait_summaries: [{ status: 'met', woke_answer: false }] }]) {
    const before = [row(0, [tool('a')]), row(1, [tool('b')], outcome), row(2, [tool('c')])]
    const { rows } = presentAssistantActivity(before)
    assert.deepEqual(rows[0].message.blocks.map(b => b.tool_use_id), ['a', 'b'])
    assert.deepEqual(rows[1].message.blocks, [])
    assert.deepEqual(rows[2].message.blocks.map(b => b.tool_use_id), ['c'])
    for (const key of Object.keys(outcome)) assert.deepEqual(rows[1].message[key], outcome[key])
  }
})

test('leading causes remain boundaries across selected fragments', () => {
  const before = [row(0, [tool('a')]), row(1, [tool('b')], { continuation_reason: 'restart' }), row(2, [tool('c')])]
  const { rows } = presentAssistantActivity(before)
  assert.deepEqual(rows[0].message.blocks.map(b => b.tool_use_id), ['a'])
  assert.deepEqual(rows[1].message.blocks.map(b => b.tool_use_id), ['b', 'c'])
})

test('saved activity crosses empty source anchors but stops at an error', () => {
  const activity = id => ({ type: 'activity', activity_id: id, entries: [] })
  const before = [row(0, [{ type: 'text', content: 'Intro' }, activity('one')]),
    row(1, [{ type: 'text', content: '' }, activity('two')]),
    row(2, [activity('three'), { type: 'error', content: 'Paused' }])]
  const { rows } = presentAssistantActivity(before)
  assert.deepEqual(rows[0].message.blocks.map(b => b.activity_id || b.type), ['text', 'one', 'two', 'three'])
  assert.deepEqual(rows[1].message.blocks, [])
  assert.equal(rows[1].key, before[1].key)
  assert.deepEqual(rows[2].message.blocks.map(b => b.type), ['error'])
  assert.deepEqual(before[0].message.blocks.map(b => b.activity_id || b.type), ['text', 'one'])
})

test('a partially folded compact fragment keeps its source range and remaining prose coordinate', () => {
  const run = start => ({ type: 'activity', activity_id: `a${start}`, start, end: start + 4, entries: [] })
  const before = [row(0, [run(0), { type: 'text', content: 'Middle.', raw_index: 4 }, run(5)]),
    row(1, [run(0), { type: 'text', content: 'Fragment prose.', raw_index: 4 }])]
  const note = { id: 'inside', activityId: 'inside', type: 'helper_result', status: 'completed',
    display_position: { assistant_message_id: before[1].message.id, block_index: 2 } }
  const { rows, positions } = presentAssistantActivity(before, { positions: new Map([[before[1].message.id, [note]]]) })
  const target = rows[0].message
  const [moved] = positions.get(target.id)
  assert.equal(moved.display_position.source_message_id, before[1].message.id)
  const output = insertPositionedActivity(target.blocks.map((item, idx) => ({ item, idx })), [moved], target.blocks, 'chat')
  assert.equal(output[0].item.positioned_entries, undefined)
  assert.equal(output.at(-1).item.positioned_entries[0].positionIndex, 2)
  assert.deepEqual(rows[1].message.blocks.map(b => [b.type, b.raw_index]), [['text', 4]])
})


test('a partial middle fragment owns its remaining tail when the next fragment joins', () => {
  const before = [row(0, [tool('a')]), row(1, [tool('b'), { type: 'text', content: 'Next phase' }, tool('c')]), row(2, [tool('d')])]
  const { rows } = presentAssistantActivity(before)
  assert.deepEqual(rows[0].message.blocks.map(b => b.tool_use_id), ['a', 'b'])
  assert.deepEqual(rows[1].message.blocks.map(b => b.tool_use_id || b.type), ['text', 'c', 'd'])
  assert.deepEqual(rows[2].message.blocks, [])
  assert.equal(rows[1].message.blocks.at(-1).source_message_id, before[2].message.id)
})
