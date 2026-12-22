/* Typing whose save got no answer, in the real ProjectFinder hooks: it saves
   by itself once Möbius answers again, never lands twice over a newer edit,
   and stops trying once only a choice can go on. */
import test, { after, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { QUERY_SHIM, HOOK_SHIM, elementsOf, flush, shimHooksFor } from './componentHooksHarness.mjs'

const hooks = shimHooksFor({
  '/components/Projects/ProjectFinder.jsx?hooks': {
    './ProjectSearch.jsx': 'export function useProjectFileIndex() { return { data: null, isError: false } }',
    '../../hooks/useHistoryDismiss.jsx': 'export function useHistoryDismiss() { return { open() {}, close() {} } }',
  },
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx?hooks')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

// The page, with its waits shortened; the retry's interval runs on demand.
const intervals = new Set()
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms, 20)),
  clearTimeout,
  setInterval: (fn, ms) => { const entry = { fn, ms }; intervals.add(entry); return entry },
  clearInterval: entry => intervals.delete(entry),
})
globalThis.document ??= { addEventListener() {}, removeEventListener() {}, hidden: false, visibilityState: 'visible' }
const waiting = () => [...intervals].filter(entry => entry.ms === 15_000)
const retryNow = () => waiting().forEach(entry => entry.fn())

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const revisionOf = async text => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
  byte => byte.toString(16).padStart(2, '0'),
).join('')

// The project on its server. `away`: how a save fails without an answer,
// after it landed ('lost') or before it arrived ('unreachable', 'host').
let server
function fileSource() {
  const own = server
  return {
    id: 'project-1',
    liveSync: true,
    keepVersion: async () => new Response(null, { status: 204 }),
    changes: async cursor => (cursor === null ? json({ cursor: 0, changes: [] }) : json(own.pages.shift() || { cursor, changes: [] })),
    filesKey: path => ['projects', 'files', 'project-1', path],
    gitStatusKey: () => ['projects', 'git', 'project-1', 'status'],
    gitDiffKey: path => ['projects', 'git', 'project-1', 'diff', path],
    files: async () => json({ entries: [] }),
    gitStatus: async () => json({ available: false }),
    gitDiff: async () => json({ available: false }),
    readFile: async path => (path in own.files
      ? json({ content: own.files[path], revision: await revisionOf(own.files[path]) })
      : json({ detail: 'Not found' }, 404)),
    writeFile: async (path, content, expected, { saveId } = {}) => {
      own.tries += 1
      if (own.away === 'unreachable') throw new TypeError('Failed to fetch')
      if (own.away === 'host') return json({ detail: 'Couldn’t reach @ana’s Möbius. Try again soon.' }, 502)
      const now = own.files[path]
      if (saveId && own.landed.has(saveId)) return json({ ok: true, revision: await revisionOf(now), content: now })
      if (now === undefined || await revisionOf(now) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      own.files[path] = content
      own.landed.add(saveId)
      if (own.away === 'lost') throw new TypeError('Failed to fetch')
      return json({ ok: true, revision: await revisionOf(content) })
    },
    invalidate: async () => {},
  }
}

beforeEach(() => {
  intervals.clear()
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {}, key: () => null, length: 0 }
  server = { files: { 'notes.txt': 'one\n' }, landed: new Set(), pages: [], tries: 0, away: null }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

const settle = async () => { for (let turn = 0; turn < 8; turn += 1) await flush() }
async function until(reached, ms = 3000) {
  for (let waited = 0; waited < ms && !reached(); waited += 10) await new Promise(resolve => setTimeout(resolve, 10))
  return reached()
}
const textOf = node => [node?.props?.children].flat(9).map(child => (typeof child === 'string' ? child : child?.props ? textOf(child) : '')).join('')

async function typeWhileAway(away, typed) {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: fileSource(), file: 'notes.txt', openFiles: ['notes.txt'], onOpenFile() {} }
  const view = renderHook(next => ProjectFinder(next), props)
  const all = () => elementsOf(view.result.current)
  const finder = {
    view,
    type: text => all().find(element => typeof element.props.onChange === 'function' && element.props.label === 'Edit notes.txt').props.onChange(text),
    text: () => all().find(element => element.props.label === 'Edit notes.txt')?.props.value,
    status: () => textOf(all().find(element => element.props.className === 'project-source-editor__state')),
    warning: () => textOf(all().find(element => element.props.className === 'projects-error' && element.props.role === 'alert')),
    button: label => all().find(element => element.type === 'button' && textOf(element).trim() === label),
  }
  await settle()
  finder.button('Edit').props.onClick()
  await settle()
  server.away = away
  finder.type(typed)
  assert.ok(await until(() => waiting().length === 1), 'it waits to try again')
  assert.equal(finder.status(), 'Not saved')
  assert.match(finder.warning(), /saves by itself when the connection is back/)
  return finder
}

test('a save that never arrived lands by itself once the connection is back', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n')
  try {
    server.away = null
    window.dispatchEvent(new Event('online'))
    assert.ok(await until(() => finder.status() === 'Saved'))
    assert.equal(server.files['notes.txt'], 'mine\n')
    assert.equal(waiting().length, 0)
  } finally { finder.view.unmount() }
})

test('a shared project whose host was away saves by itself, and the notice names the host', async () => {
  const finder = await typeWhileAway('host', 'mine\n')
  try {
    assert.match(finder.warning(), /Couldn’t reach @ana’s Möbius/)
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.status() === 'Saved'))
    assert.equal(server.files['notes.txt'], 'mine\n')
  } finally { finder.view.unmount() }
})

for (const how of ['the retry', 'a refresh']) {
  test(`${how} after a lost answer keeps a newer edit of the same line`, async () => {
    const finder = await typeWhileAway('lost', 'mine\n')
    try {
      server.files['notes.txt'] = 'theirs\n'
      server.away = null
      if (how === 'the retry') retryNow()
      else server.pages.push({ cursor: 1, changes: [{ path: 'notes.txt' }] })
      assert.ok(await until(() => finder.status() === 'Saved'))
      assert.equal(finder.text(), 'theirs\n')
      assert.equal(server.files['notes.txt'], 'theirs\n')
      assert.equal(waiting().length, 0)
    } finally { finder.view.unmount() }
  })
}

test('a refresh that finds the text already saved clears the warning', async () => {
  const finder = await typeWhileAway('lost', 'mine\n')
  try {
    server.away = null
    server.pages.push({ cursor: 1, changes: [{ path: 'notes.txt' }] })
    assert.ok(await until(() => finder.status() === 'Saved'))
    assert.equal(finder.warning(), '')
    assert.equal(waiting().length, 0)
  } finally { finder.view.unmount() }
})

test('a file removed meanwhile asks what to do and is not tried again', async () => {
  const finder = await typeWhileAway('unreachable', 'mine\n')
  try {
    delete server.files['notes.txt']
    server.away = null
    retryNow()
    assert.ok(await until(() => finder.button('Keep as a new file')))
    assert.equal(waiting().length, 0)
    assert.doesNotMatch(finder.warning(), /saves by itself/)
    const tries = server.tries
    window.dispatchEvent(new Event('online'))
    await new Promise(resolve => setTimeout(resolve, 80))
    assert.equal(server.tries, tries)
    assert.equal(finder.text(), 'mine\n')
  } finally { finder.view.unmount() }
})
