// A failed comparison must reach the report whatever it compared. Node prints
// both values in full and compares the printouts in quadratic memory, so one
// element of a rendered page took 7-9 GB and lost the failure.
import { test } from 'node:test'
import assert from 'node:assert/strict'

const failure = check => {
  try { check() } catch (error) { return error }
  return null
}

/** A page-like graph: every element reaches all the others. */
function page(size = 400) {
  const nodes = Array.from({ length: size }, (_, key) => ({ type: 'div', key }))
  nodes.forEach((node, i) => Object.assign(node, {
    parentNode: nodes[i >> 1], nextSibling: nodes[i + 1] ?? null, child: nodes[(i * 2 + 1) % size],
  }))
  return nodes
}

const used = () => process.memoryUsage().rss
const FEW = 200 * 1024 * 1024

for (const [name, check] of [
  ['equal', () => assert.equal(page()[3], null)],
  ['equal with a message', () => assert.equal(page()[3], null, 'the row is gone')],
  ['notEqual', () => { const [node] = page(); assert.notEqual(node, node) }],
  ['deepEqual', () => assert.deepEqual([page()[3]], [null])],
  ['deepEqual of long lists', () => assert.deepEqual(Array(20000).fill(1), Array(20000).fill(2))],
  ['equal of long texts', () => assert.equal('a\n'.repeat(20000), 'b\n'.repeat(20000))],
]) {
  test(`${name}: values too large to print fail with a short message`, () => {
    const before = used()
    const error = failure(check)
    assert.equal(error?.name, 'AssertionError')
    assert.match(error.message, /too large to print/)
    assert.equal(error.message.length < 2000, true)
    assert.equal(used() - before < FEW, true, 'printing them would take gigabytes')
  })
}

test('the message given to the assertion is kept', () => {
  assert.match(failure(() => assert.equal(page()[3], null, 'the row is gone')).message, /^the row is gone/)
})

test('ordinary failures keep the full comparison, and passing checks pass', () => {
  assert.match(failure(() => assert.deepEqual({ a: 1, b: [2] }, { a: 1, b: [3] })).message, /\+ {3}|\+ {5}2/)
  assert.equal(failure(() => assert.equal(1, 2)).generatedMessage, true)
  const own = new TypeError('mine')
  assert.equal(failure(() => assert.equal(1, 2, own)), own)
  assert.equal(failure(() => assert.equal(1)).code, 'ERR_MISSING_ARGS')
  const [node] = page()
  assert.equal(node, node)
  assert.deepEqual({ rows: [1, { a: 2 }] }, { rows: [1, { a: 2 }] })
  assert.notEqual(node, null)
  assert.notDeepEqual([1], [2])
})

test('a failure is reported at the test that made it, printed in full or not', () => {
  for (const error of [failure(() => assert.equal(1, 2)), failure(() => assert.equal(page()[3], null))]) {
    const [first] = error.stack.split('\n').filter(line => /^ +at /.test(line))
    assert.match(first, /boundedAssert\.test\.js/)
  }
})

test('millions of items are refused without listing them', () => {
  const before = used()
  const many = Array(3_000_000).fill(1)
  for (const value of [many, new Set(many.keys())]) {
    assert.match(failure(() => assert.deepEqual(value, null)).message, /too large to print/)
  }
  assert.equal(used() - before < 2 * FEW, true)
})

test('a repeated value is counted as often as it is printed, a value inside itself once', () => {
  const shared = { rows: Array(300).fill('x') }
  assert.match(failure(() => assert.deepEqual(Array(20).fill(shared), [])).message, /too large to print/)
  assert.doesNotMatch(failure(() => assert.equal({ size: 5e6, length: 5e6 }, null)).message, /too large to print/)
  const loop = { name: 'loop' }
  loop.self = loop
  assert.doesNotMatch(failure(() => assert.equal(loop, null)).message, /too large to print/)
})
