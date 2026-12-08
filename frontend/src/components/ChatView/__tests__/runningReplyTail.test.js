/* A helper delivered mid-reply leaves the next segment empty for a moment:
 * the reply itself shows the turn working, never a separate Thinking row. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { presentAssistantActivity, runningReplyAtTail } from '../assistantReplies.js'

const tool = id => ({ type: 'tool', tool: 'Bash', tool_use_id: id, status: 'done' })
const reply = blocks => ({ role: 'assistant', id: 'run:assistant:1', blocks, content: '' })
const helper = { role: 'user', hidden: true, steered: true, kind: 'delegation_result', source_work_id: 'goal' }

test('the running reply ending in activity owns the wait after a joining hidden delivery', () => {
  const messages = [{ role: 'user', content: 'go' }, reply([tool('a')]), helper]
  assert.equal(runningReplyAtTail(messages, 1, 'run'), true)
  // Also before any delivery: the reply is the transcript's tail.
  assert.equal(runningReplyAtTail(messages.slice(0, 2), 1, 'run'), true)
})

test('a new turn, prose tail, or a carrier that does not join keeps the Thinking row', () => {
  const messages = [reply([tool('a')]), helper]
  assert.equal(runningReplyAtTail(messages, 0, null), false)
  assert.equal(runningReplyAtTail(messages, 0, 'other-run'), false)
  assert.equal(runningReplyAtTail([reply([tool('a'), { type: 'text', content: 'Done.' }]), helper], 0, 'run'), false)
  assert.equal(runningReplyAtTail([reply([tool('a')]), { ...helper, kind: 'peer_message' }], 0, 'run'), false)
  assert.equal(runningReplyAtTail([reply([tool('a')]), { role: 'user', content: 'owner' }], 0, 'run'), false)
  assert.equal(runningReplyAtTail([{ role: 'user', content: 'go' }], 0, 'run'), false)
  // A finished Goal or Wait outcome ends the stretch: the next segment opens a
  // new one below it, so the Thinking row stays.
  assert.equal(runningReplyAtTail([{ ...reply([tool('a')]), goal_summaries: [{ id: 'g' }] }, helper], 0, 'run'), false)
})

test('the waiting stretch and the first event of the next segment are one live stretch', () => {
  const row = (n, blocks) => ({ key: `k${n}`, index: n, notes: [],
    message: { role: 'assistant', id: `run:assistant:${n + 1}`, blocks, content: '' } })
  // Waiting: the last row is marked live in place.
  const waiting = presentAssistantActivity([row(0, [tool('a')])], { activeIndex: 0 }).rows
  assert.equal(waiting[0].message.blocks.at(-1).reply_activity_live, true)
  // The first thought arrives: it extends the same stretch, still live.
  const thinking = { type: 'thinking', content: 'next', thinking_id: 't' }
  const joined = presentAssistantActivity([row(0, [tool('a')]), row(1, [thinking])], { activeIndex: 1 }).rows
  assert.deepEqual(joined[0].message.blocks.map(b => b.type), ['tool', 'thinking'])
  assert.equal(joined[0].message.blocks.at(-1).reply_activity_live, true)
  assert.deepEqual(joined[1].message.blocks, [])
})
