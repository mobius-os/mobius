import test from 'node:test'
import assert from 'node:assert/strict'
import { sharedEdges, splitDiffRows } from '../projectSplitDiff.js'

const line = (type, text, oldNo = null, newNo = null) => ({ type, text, oldNo, newNo })

test('context lines appear on both sides of a side-by-side diff', () => {
  const rows = splitDiffRows([line('context', 'same', 1, 1)])
  assert.deepEqual(rows.map(row => row.kind), ['context'])
  assert.equal(rows[0].left, rows[0].right)
})

test('a deletion run pairs with the following addition run, padding the shorter side', () => {
  const rows = splitDiffRows([
    line('del', 'a', 2), line('del', 'b', 3),
    line('add', 'A', null, 2),
    line('context', 'tail', 4, 3),
  ])
  assert.deepEqual(rows.map(row => [row.kind, row.left?.text ?? null, row.right?.text ?? null]), [
    ['change', 'a', 'A'],
    ['change', 'b', null],
    ['context', 'tail', 'tail'],
  ])
})

test('pure additions leave the saved side empty and meta lines span both sides', () => {
  const rows = splitDiffRows([line('add', 'new', null, 1), line('meta', '\\ No newline at end of file')])
  assert.deepEqual(rows.map(row => row.kind), ['change', 'meta'])
  assert.equal(rows[0].left, null)
})

test('only the differing middle of a paired line is marked', () => {
  assert.deepEqual(sharedEdges('orbs pulse', 'orbs pulse slowly'), { prefix: 10, suffix: 0 })
  assert.deepEqual(sharedEdges('speed: 2.0,', 'speed: 2.4,'), { prefix: 9, suffix: 1 })
  assert.deepEqual(sharedEdges('same', 'same'), { prefix: 4, suffix: 0 })
})
