import assert from 'node:assert/strict'
import { readdir, readFile } from 'node:fs/promises'
import test from 'node:test'
// A frontend dev dependency; the harness job installs frontend deps first.
import { parse } from '../frontend/node_modules/acorn/dist/acorn.mjs'

// Playwright's signature is waitForFunction(fn, arg, options). Passing
// `{ timeout }` second hands it to fn as its argument, so the timeout is
// silently ignored and a stuck wait only fails at the whole test's timeout.
// Options must go third, with `undefined` as arg when fn takes none.

const OPTION_KEYS = new Set(['timeout', 'polling', 'signal'])

function misplacedOptions(source) {
  const found = []
  const visit = (node) => {
    if (typeof node?.type !== 'string') return
    const [, arg, ...rest] = node.arguments ?? []
    if (node.type === 'CallExpression'
        && node.callee.property?.name === 'waitForFunction'
        && arg?.type === 'ObjectExpression' && rest.length === 0
        && arg.properties.some(({ key }) => OPTION_KEYS.has(key?.name ?? key?.value))) {
      found.push(node.loc.start.line)
    }
    for (const value of Object.values(node)) [value].flat().forEach(visit)
  }
  visit(parse(source, { ecmaVersion: 'latest', sourceType: 'module', locations: true }))
  return found
}

// The browser tests, and the scripts that drive a browser outside them.
async function browserSources() {
  const sources = []
  for (const dir of ['../tests/', '../backend/scripts/']) {
    const root = new URL(dir, import.meta.url)
    for (const name of await readdir(root, { recursive: true })) {
      if (!name.endsWith('.mjs') || name.includes('node_modules')) continue
      sources.push({ name: `${dir.slice(3)}${name}`, source: await readFile(new URL(name, root), 'utf8') })
    }
  }
  return sources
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
  for (const { name, source } of await browserSources()) {
    for (const line of misplacedOptions(source)) offenders.push(`${name}:${line}`)
  }
  assert.deepEqual(offenders, [], (
    'waitForFunction(fn, { timeout }) passes the options as fn\'s argument '
    + 'and ignores the timeout; use waitForFunction(fn, undefined, { timeout }).'
  ))
})
