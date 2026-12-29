import { test } from 'node:test'
import assert from 'node:assert/strict'

import { keepUnchangedEntries, keepUnchangedMessages } from '../chatMessageList.js'

test('an earlier assistant completion is not hidden by an unchanged newer user row', () => {
  const prior = [
    { role: 'user', content: 'first', ts: 1, cid: 'q1' },
    {
      role: 'assistant',
      content: 'Opening update',
      blocks: [
        { type: 'text', content: 'Opening update' },
        { type: 'tool', tool: 'Bash', status: 'done', tool_use_id: 'tool-1' },
      ],
    },
    { role: 'user', content: 'next message', ts: 3, cid: 'q2' },
  ]
  const completed = [
    prior[0],
    {
      role: 'assistant',
      content: 'Opening update\n\nProgress update\n\nFinal reply',
      blocks: [
        { type: 'text', content: 'Opening update' },
        { type: 'tool', tool: 'Bash', status: 'done', tool_use_id: 'tool-1' },
        { type: 'text', content: 'Progress update' },
        { type: 'text', content: 'Final reply' },
      ],
    },
    prior[2],
  ]

  const kept = keepUnchangedMessages(prior, structuredClone(completed))
  assert.deepEqual(kept, completed, 'the mounted transcript must accept completed blocks before the latest row')
  assert.notEqual(kept, prior)
  assert.equal(kept[0], prior[0], 'the rows around it keep their objects')
  assert.equal(kept[2], prior[2])
})

test('identical rendered chat windows remain equal', () => {
  const rows = [
    { role: 'user', content: 'hello', ts: 1, cid: 'q1' },
    {
      role: 'assistant',
      content: 'hi',
      blocks: [{ type: 'text', content: 'hi' }],
    },
  ]
  assert.equal(keepUnchangedMessages(rows, rows), rows)
  assert.equal(keepUnchangedMessages(rows, structuredClone(rows)), rows)
})

test('earlier message metadata that changes rendering is not treated as equal', () => {
  const base = [
    {
      role: 'assistant', content: '', ts: 1,
      blocks: [{ type: 'error', message: 'Paused', resumable: false }],
    },
    { role: 'user', content: 'continue', ts: 2, cid: 'q2' },
  ]
  const resumable = [
    {
      ...base[0],
      blocks: [{ type: 'error', message: 'Paused', resumable: true }],
    },
    base[1],
  ]
  const kept = keepUnchangedMessages(base, structuredClone(resumable))
  assert.equal(kept[0].blocks[0].resumable, true)
  assert.equal(kept[1], base[1])
})

test('a refreshed page keeps each unchanged reply as the same object, wherever it moved', () => {
  const rows = [
    { id: 'a', role: 'user', content: 'first' },
    { id: 'b', role: 'assistant', content: 'answer' },
    { role: 'assistant', content: 'an older row without an id' },
  ]
  const older = { id: 'z', role: 'user', content: 'earlier' }
  const kept = keepUnchangedMessages(rows, structuredClone([older, ...rows]))
  assert.deepEqual(kept, [older, ...rows])
  assert.deepEqual(kept.slice(1).map((row, index) => row === rows[index]), [true, true, true])
})

test('removing, reordering and replacing rows are still changes', () => {
  const rows = [{ id: 'a', content: '1' }, { id: 'b', content: '2' }]
  assert.deepEqual(keepUnchangedMessages(rows, structuredClone(rows.slice(1))), [rows[1]])
  assert.deepEqual(keepUnchangedMessages(rows, [{ ...rows[1] }, { ...rows[0] }]), [rows[1], rows[0]])
  assert.deepEqual(keepUnchangedMessages(rows, []), [])
})

test('a refreshed map keeps equal values, and an equal map is the earlier one', () => {
  const prior = new Map([[1, [{ id: 'a', body: 'one' }]], [4, [{ id: 'b', body: 'two' }]]])
  assert.equal(keepUnchangedEntries(prior, structuredClone(prior)), prior)

  const edited = structuredClone(prior).set(4, [{ id: 'b', body: 'edited' }])
  const kept = keepUnchangedEntries(prior, edited)
  assert.deepEqual([...kept], [...edited])
  assert.equal(kept.get(1), prior.get(1))

  assert.deepEqual([...keepUnchangedEntries(prior, new Map([[1, prior.get(1)]])).keys()], [1],
    'a removed entry leaves with the refresh')
  const moved = new Map([[2, structuredClone(prior.get(1))], [4, prior.get(4)]])
  assert.deepEqual([...keepUnchangedEntries(prior, moved)], [...moved], 'a moved entry sits at its new place')
})
