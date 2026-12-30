// `node:assert/strict` for this suite, with one difference: a comparison that
// fails on values too large to print says so instead of printing them.
//
// Node builds a failure message by printing both values in full (every item,
// 1000 levels deep) and comparing the printouts line by line in a table that
// grows with the square of their length. An element of a rendered page reaches
// the whole page through its parent, so `assert.equal(find('.row'), null)`
// failing took 7-9 GB, which had the kernel kill the test file, or a
// neighbour, before the failure was ever reported. A message passed to the
// assertion does not help: Node appends the comparison to it.
//
// The module loaders of both suites (vite-env-loader.mjs, react-loader.mjs)
// resolve a test's `node:assert/strict` here.
import assert from 'node:assert/strict'
import { inspect, isDeepStrictEqual } from 'node:util'

// Two values of this many lines compare in about 150 MB.
const PRINTABLE_LINES = 2000

/** Whether printing `value` in full stays within the limit. Counts what Node
 * would print, so an object reached twice counts twice, and only a value
 * inside itself is not entered again. */
function printable(value) {
  let left = PRINTABLE_LINES
  const inside = new Set()
  const visit = item => {
    if (typeof item === 'string') left -= item.split('\n', left + 1).length
    else left -= 1
    if (left < 0) return false
    if (item === null || typeof item !== 'object' && typeof item !== 'function') return true
    if (inside.has(item)) return true
    // Checked before listing the contents, which for millions of items is
    // itself what this avoids.
    if (itemCount(item) > left) return false
    inside.add(item)
    const fits = parts(item).every(visit)
    inside.delete(item)
    return fits
  }
  return visit(value)
}

function itemCount(item) {
  if (Array.isArray(item) || ArrayBuffer.isView(item)) return item.length ?? 0
  return item instanceof Map || item instanceof Set ? item.size : 0
}

function parts(item) {
  if (ArrayBuffer.isView(item)) return Array(itemCount(item)).fill(0)
  const own = Reflect.ownKeys(item)
    .map(key => Object.getOwnPropertyDescriptor(item, key))
    .filter(property => property?.enumerable && 'value' in property)
    .map(property => property.value)
  if (item instanceof Map) return [...item.keys(), ...item.values(), ...own]
  if (item instanceof Set) return [...item, ...own]
  return own
}

const outline = value => inspect(value, { depth: 0, maxArrayLength: 5, maxStringLength: 300, breakLength: Infinity }).slice(0, 400)

function bound(name, holds) {
  const original = assert[name]
  function comparison(...args) {
    const [actual, expected, message] = args
    // A missing argument is the original's to report.
    if (args.length < 2) return original(...args)
    if (holds(actual, expected)) return undefined
    if (message instanceof Error || printable(actual) && printable(expected)) {
      try {
        return original(...args)
      } catch (error) {
        // The report starts at the failing test, not at this wrapper.
        if (typeof error?.stack === 'string') error.stack = error.stack.replace(/^ +at .*boundedAssert\.mjs.*\n/gm, '')
        throw error
      }
    }
    throw new assert.AssertionError({
      message: `${message ?? `assert.${name} failed`} (values too large to print; compare a property of them, or a boolean)`,
      actual: outline(actual),
      expected: outline(expected),
      operator: name,
      stackStartFn: comparison,
    })
  }
  assert[name] = comparison
}

for (const name of ['equal', 'strictEqual']) bound(name, Object.is)
for (const name of ['notEqual', 'notStrictEqual']) bound(name, (a, b) => !Object.is(a, b))
for (const name of ['deepEqual', 'deepStrictEqual']) bound(name, isDeepStrictEqual)
for (const name of ['notDeepEqual', 'notDeepStrictEqual']) bound(name, (a, b) => !isDeepStrictEqual(a, b))

export default assert
