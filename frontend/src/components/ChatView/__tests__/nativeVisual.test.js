/* Keep native chart and stage data explicit, bounded, and inert. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { parseVisual } from '../markdown/nativeVisual.js'

const parse = data => parseVisual(JSON.stringify(data))
const loss = { kind: 'loss-curve', title: 'Loss curves', samples: [[2, 2], [1, 1.2], [.4, 1.5]] }
const flow = { kind: 'flow', title: 'Transformer', steps: [
  { label: 'Tokens', detail: 'Start here.' },
  { label: 'Attention', detail: 'Use context.', marks: [['cat', '65%']] },
] }

test('loss samples keep their supplied order and valid selection', () => {
  const parsed = parse({ ...loss, initial: 1 })
  assert.deepEqual(parsed, { ...loss, caption: null, initial: 1 })
  assert.equal(parse({ ...loss, initial: 99 }).initial, 2)
})

test('diagram stages carry only the data the native diagram needs', () => {
  const payload = structuredClone(flow)
  payload.steps[0].html = '<script>alert(1)</script>'
  assert.deepEqual(parse(payload), {
    ...flow,
    caption: null,
    initial: 0,
    steps: [{ ...flow.steps[0], marks: [] }, flow.steps[1]],
  })
})

test('malformed or unsupported inputs remain ordinary code', () => {
  assert.equal(parseVisual('{'), null)
  assert.equal(parseVisual(' '.repeat(20000) + JSON.stringify(loss)), null)
  assert.equal(parse({ ...loss, samples: Array(501).fill([1, 2]) }), null)
  assert.equal(parse({ ...flow, steps: Array(9).fill(flow.steps[0]) }), null)
  assert.equal(parse({ ...loss, samples: [[1, 2], [null, 3]] }), null)
  assert.equal(parse({ ...loss, samples: [[1, 2], [1]] }), null)
  assert.equal(parse({ ...flow, steps: [{ label: 'Empty' }, ...flow.steps] }), null)
  assert.equal(parse({ ...flow, kind: 'html' }), null)
})
