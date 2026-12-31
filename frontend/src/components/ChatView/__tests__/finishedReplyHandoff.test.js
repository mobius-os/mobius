import test from 'node:test'
import assert from 'node:assert/strict'
import { beginFinishedReplyHandoff, beginKeptReplyHandoff, keepPaintedReply, reconcileFinishedReplyHandoff } from '../finishedReplyHandoff.js'

const prior = { role: 'assistant', id: 'prior', ts: 1, run_ended_ts: 2, blocks: [{ type: 'text', content: 'Prior' }] }
const finished = { role: 'assistant', id: 'reply', ts: 10, run_ended_ts: 20,
  blocks: [{ type: 'text', content: 'The complete answer.' }], content: 'The complete answer.' }
const partial = { role: 'assistant', id: 'reply', ts: 10, blocks: [{ type: 'text', content: 'The' }] }
const saved = { ...finished, ts: 11 }
const handoff = () => beginFinishedReplyHandoff('reply', [prior, finished], 'run-1')
const reconcile = (owner, serverMessages, mergedMessages = serverMessages, serverRunId = null) =>
  reconcileFinishedReplyHandoff(owner, { serverMessages, mergedMessages, serverRunId })

test('only an explicitly promoted terminal reply begins a scoped handoff', () => {
  assert.equal(beginFinishedReplyHandoff('missing', [prior]), null)
  assert.equal(beginFinishedReplyHandoff('reply', [partial]), null)
  assert.equal(reconcile(null, [prior]).handoff, null)
  assert.equal(handoff().replyId, 'reply')
})

test('a missing or same-id partial snapshot preserves only the just-finished prose', () => {
  const hidden = { role: 'user', hidden: true, cid: 'new-metadata', ts: 25, content: '' }
  const missing = reconcile(handoff(), [prior, hidden])
  assert.deepEqual(missing.messages.map(row => row.id || row.cid), ['prior', 'reply', 'new-metadata'])
  assert.equal(missing.handoff.replyId, 'reply')
  const stale = reconcile(handoff(), [prior, partial, hidden])
  assert.equal(stale.messages[1].content, finished.content)
  assert.deepEqual(stale.messages[1].blocks, finished.blocks)
  assert.equal(stale.messages[2], hidden, 'unrelated server metadata is not vetoed')
})

test('a missing reply returns to where it started, before rows written during its run', () => {
  const answer = { role: 'user', hidden: true, cid: 'answer-record', ts: 15, content: '' }
  const missing = reconcile(handoff(), [prior, answer])
  assert.deepEqual(missing.messages.map(row => row.id || row.cid), ['prior', 'reply', 'answer-record'])
})

test('canonical saved content consumes the handoff; later replacement is authoritative', () => {
  const acknowledged = reconcile(handoff(), [prior, saved])
  assert.equal(acknowledged.handoff, null)
  const removed = reconcile(acknowledged.handoff, [prior])
  assert.deepEqual(removed.messages, [prior])
  const newer = { role: 'assistant', id: 'newer', ts: 30, run_ended_ts: 31, blocks: [{ type: 'text', content: 'New' }] }
  assert.deepEqual(reconcile(handoff(), [prior, newer]).messages, [prior, newer], 'a newer run replaces the unresolved handoff')
})

test('a same-run terminal correction wins over different streamed wording on the first and later reads', () => {
  const corrected = { ...finished, run_ended_ts: 21, content: 'Canonical corrected wording.',
    blocks: [{ type: 'text', content: 'Canonical corrected wording.' }] }
  const first = reconcile(handoff(), [prior, corrected])
  assert.equal(first.handoff, null, 'the terminal persistence boundary, not text equality, ends the handoff')
  assert.equal(first.messages[1].content, corrected.content)
  const repeated = reconcile(first.handoff, [prior, corrected])
  assert.equal(repeated.messages[1].content, corrected.content)
  assert.deepEqual(reconcile(repeated.handoff, [prior]).messages, [prior],
    'later authoritative removal is not vetoed by the old stream')
  const earlier = reconcile(handoff(), [prior, { ...corrected, run_ended_ts: 19 }])
  assert.equal(earlier.handoff?.replyId, 'reply', 'an older terminal projection does not acknowledge the new stream')
  assert.equal(earlier.messages[1].content, finished.content)
})

// A handoff lives in one chat's view (ChatView is mounted per chat), so only
// another physical run ends it.
test('the handoff does not leak to a different physical run', () => {
  assert.deepEqual(reconcile(handoff(), [prior], [prior], 'run-2').messages, [prior])
})

test('a reply another one takes over from stays, until a read shows how it ended', () => {
  const items = [{ type: 'text', content: 'The complete' }]
  const keep = rows => keepPaintedReply(rows, { items, assistantMessageId: 'reply' })
  assert.deepEqual(keep([prior]).map(row => [row.id, row.content]), [['prior', undefined], ['reply', 'The complete']])
  assert.deepEqual(keep([prior, partial]).map(row => row.content), [undefined, 'The complete'], 'a shorter saved copy catches up')
  for (const saved of [finished, { ...partial, blocks: [{ type: 'text', content: 'The complete answer' }] }]) {
    const rows = [prior, saved]
    assert.equal(keep(rows), rows, 'a saved copy that ended or says more stays')
  }
  const kept = beginKeptReplyHandoff('reply', 'other', keep([prior]), 'run-2', 25)
  const stale = reconcile(kept, [prior], [prior], 'run-2')
  assert.deepEqual(stale.messages.map(row => row.id), ['prior', 'reply'], 'a read without it does not take it away')
  const read = reconcile(stale.handoff, [prior, finished], [prior, finished], 'run-2')
  assert.equal(read.handoff, null, 'its saved end is the end this tab missed, whenever it was')
  assert.deepEqual(read.messages, [prior, finished])
})

test('the part of a reply before a message sent into it is never held over what the server saves', () => {
  const kept = keepPaintedReply([prior], { items: [{ type: 'text', content: 'The complete' }], assistantMessageId: 'reply' })
  assert.equal(beginKeptReplyHandoff('reply', 'reply:assistant:2', kept, 'run-1', 25), null)
  assert.equal(beginKeptReplyHandoff('reply:assistant:2', 'reply:assistant:3', [{ ...partial, id: 'reply:assistant:2' }], 'run-1', 25), null)
  assert.equal(beginKeptReplyHandoff('reply', 'resumed', kept, 'run-1', 25).replyId, 'reply', 'another run may still lack it')
})
