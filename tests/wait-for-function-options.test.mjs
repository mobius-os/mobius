import assert from 'node:assert/strict'
import { readdir, readFile } from 'node:fs/promises'
import test from 'node:test'

// Playwright's signature is waitForFunction(fn, arg, options). Passing
// `{ timeout }` second hands it to fn as its argument, so the timeout is
// silently ignored and a stuck wait only fails at the whole test's timeout.
// Options must go third, with `undefined` as arg when fn takes none.

const CALL = /\bwaitForFunction\s*\(/g
const REGEX_PREFIX = /(^|[(,=:[!&|?{};+\-*%<>~^]|\breturn|\btypeof|\bcase)\s*$/

// Index just past the token starting at i when it is a string, template,
// comment or regex literal, so brackets and commas inside it do not count;
// otherwise i itself.
function skipLiteral(source, i, before) {
  const ch = source[i]
  const next = source[i + 1]
  if (ch === '/' && next === '/') return source.indexOf('\n', i) + 1 || source.length
  if (ch === '/' && next === '*') return source.indexOf('*/', i + 2) + 2 || source.length
  if (ch === '"' || ch === "'") {
    for (i += 1; i < source.length && source[i] !== ch; i += 1) {
      if (source[i] === '\\') i += 1
    }
    return i + 1
  }
  if (ch === '`') {
    for (i += 1; i < source.length && source[i] !== '`'; i += 1) {
      if (source[i] === '\\') i += 1
      else if (source[i] === '$' && source[i + 1] === '{') {
        i = scanGroup(source, i + 2, null) // index of the closing brace
      }
    }
    return i + 1
  }
  if (ch === '/' && REGEX_PREFIX.test(before)) {
    let inClass = false
    for (i += 1; i < source.length; i += 1) {
      if (source[i] === '\\') i += 1
      else if (source[i] === '[') inClass = true
      else if (source[i] === ']') inClass = false
      else if (source[i] === '/' && !inClass) break
    }
    return i + 1
  }
  return i
}

// Scan from i to the bracket closing the current group and return its index,
// recording top-level argument text in args when given.
function scanGroup(source, i, args) {
  let depth = 0
  let start = i
  while (i < source.length) {
    const skipped = skipLiteral(source, i, source.slice(start, i))
    if (skipped !== i) { i = skipped; continue }
    const ch = source[i]
    if (ch === '(' || ch === '[' || ch === '{') depth += 1
    else if (ch === ')' || ch === ']' || ch === '}') {
      if (depth === 0) {
        if (args) {
          const last = source.slice(start, i).trim()
          if (last) args.push(last)
        }
        return i
      }
      depth -= 1
    } else if (ch === ',' && depth === 0 && args) {
      args.push(source.slice(start, i).trim())
      start = i + 1
    }
    i += 1
  }
  return source.length
}

function callArguments(source, openParen) {
  const args = []
  scanGroup(source, openParen + 1, args)
  return args
}

function misplacedOptions(source) {
  const found = []
  for (const match of source.matchAll(CALL)) {
    const args = callArguments(source, match.index + match[0].length - 1)
    if (args.length !== 2) continue
    if (/^\{\s*(timeout|polling|signal)\s*[:,}]/.test(args[1])) {
      found.push(source.slice(0, match.index).split('\n').length)
    }
  }
  return found
}

async function browserTestSources() {
  const dir = new URL('./', import.meta.url)
  const names = (await readdir(dir, { recursive: true }))
    .filter((name) => name.endsWith('.mjs') && !name.includes('node_modules'))
  return Promise.all(names.map(async (name) => ({
    name,
    source: await readFile(new URL(name, dir), 'utf8'),
  })))
}

test('detector flags options in the arg slot and nothing else', () => {
  assert.deepEqual(misplacedOptions(
    'await page.waitForFunction(() => a(")", `${b(1, 2)}`, /[)]/), { timeout: 5 })',
  ), [1])
  assert.deepEqual(misplacedOptions(
    'page.waitForFunction(\n  () => x,\n  {\n    polling: 100,\n  },\n)',
  ), [1])
  assert.deepEqual(misplacedOptions(
    'page.waitForFunction(() => x, { timeout })',
  ), [1])
  assert.deepEqual(misplacedOptions(
    'page.waitForFunction(() => x, { signal: ac.signal })',
  ), [1])
  assert.deepEqual(misplacedOptions(
    'page.waitForFunction(() => x, undefined, { timeout: 5 })',
  ), [])
  assert.deepEqual(misplacedOptions(
    'page.waitForFunction(({ id }) => id, { id: 1 })',
  ), [])
  assert.deepEqual(misplacedOptions(
    'page.waitForFunction((id) => id, chatId, { timeout: 5 })',
  ), [])
})

test('browser tests pass waitForFunction options third, not as arg', async () => {
  const offenders = []
  for (const { name, source } of await browserTestSources()) {
    if (name === 'wait-for-function-options.test.mjs') continue
    for (const line of misplacedOptions(source)) offenders.push(`${name}:${line}`)
  }
  assert.deepEqual(offenders, [], (
    'waitForFunction(fn, { timeout }) passes the options as fn\'s argument '
    + 'and ignores the timeout; use waitForFunction(fn, undefined, { timeout }).'
  ))
})
