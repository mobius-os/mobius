/* Co-edited typing the server never confirmed, handed back by the editor's
   session (lib/liveDocument.js `onEnd`), has an owner from the moment the
   handover starts: the project left before the hand-back is read still keeps
   it, a file still being handed over opens only once it has been, so newer
   typing is never made without it, and kept typing that waits for a choice
   opens beside that choice. Drives the real ProjectFinder hooks. (A plain
   text file: a Markdown preview needs a DOM this suite does not have.) */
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
const { keepTypingUntilSaved, takeKeptTyping } = await vite.ssrLoadModule('/src/lib/projectTextSave.js')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

// The page: its listeners, and whether closing or reloading it would ask.
globalThis.window = Object.assign(new EventTarget(), { setTimeout, clearTimeout, setInterval, clearInterval })
globalThis.document ??= { addEventListener() {}, removeEventListener() {}, hidden: false, visibilityState: 'visible' }
function unloadAsks() {
  const event = new Event('beforeunload', { cancelable: true })
  globalThis.window.dispatchEvent(event)
  return event.defaultPrevented
}

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const revisionOf = async text => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
  byte => byte.toString(16).padStart(2, '0'),
).join('')

// The project's files on its server: what reads answer and what saves sent.
// Each test has its own; a save still running from an earlier test reaches
// that test's server.
let server
function fileSource() {
  const server = currentServer()
  return {
    id: 'project-1',
    documentUrl: 'wss://example.test/projects/project-1/document',
    changes: async () => json({ cursor: 1, changes: [] }),
    filesKey: path => ['projects', 'files', 'project-1', path],
    gitStatusKey: () => ['projects', 'git', 'project-1', 'status'],
    gitDiffKey: path => ['projects', 'git', 'project-1', 'diff', path],
    files: async () => json({ entries: [] }),
    gitStatus: async () => json({ available: false }),
    gitDiff: async () => json({ available: false }),
    readFile: async path => {
      server.reads.push(path)
      const file = server.files[path]
      return file ? json({ content: file, revision: await revisionOf(file) }) : json({ detail: 'Not found' }, 404)
    },
    writeFile: async (path, content, expected) => {
      server.writes.push({ path, content })
      if (server.down) return json({ detail: 'Service unavailable' }, 503)
      if (await revisionOf(server.files[path]) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      server.files[path] = content
      return json({ ok: true, revision: await revisionOf(content) })
    },
    invalidate: async () => {},
  }
}

const currentServer = () => server

beforeEach(() => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {}, key: () => null, length: 0 }
  server = { files: { 'notes.txt': 'one\ntwo\n' }, reads: [], writes: [], down: false }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

function openFinder() {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: fileSource(), file: 'notes.txt', openFiles: ['notes.txt'], onOpenFile() {} }
  const view = renderHook(next => ProjectFinder(next), props)
  const all = () => elementsOf(view.result.current)
  return {
    view,
    editor: () => all().find(element => typeof element.props.onChange === 'function' && element.props.label === 'Edit notes.txt'),
    text: () => all().filter(element => typeof element.props.children === 'string').map(element => element.props.children).join('\n'),
    button: label => all().find(element => element.type === 'button' && [element.props.children].flat().includes(label)),
  }
}

const settle = async () => { for (let turn = 0; turn < 8; turn += 1) await flush() }
// Waits (up to two seconds) for what hashing and saving reach in their time.
async function until(reached) {
  for (let waited = 0; waited < 2000 && !reached(); waited += 10) await new Promise(resolve => setTimeout(resolve, 10))
  return reached()
}

// The open file co-edited: its session up, typing in it, not yet confirmed.
async function coEditing(finder, typed) {
  await settle()
  finder.button(' Edit').props.onClick()
  await settle()
  const live = finder.editor().props.live
  live.onUp('one\ntwo\n')
  await settle()
  finder.editor().props.onChange(typed)
  live.onPending(true)
  await settle()
  return live
}

test('typing the session hands back just before the project is left is kept and saved', async () => {
  const finder = openFinder()
  const live = await coEditing(finder, 'one\ntwo\nmine\n')
  // The session refuses the push while the editor is still open, and the
  // project is left before the hand-back is read.
  live.onEnd({ mounted: true, pending: true, reason: 'refused', text: 'one\ntwo\nmine\n', base: 'one\ntwo\n' })
  finder.view.unmount()
  assert.equal(unloadAsks(), true, 'owned, and protected, from the moment it was handed back')
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n'), 'the store saved it')
  assert.ok(await until(() => !unloadAsks()))
})

test('a file whose earlier typing is still being handed over opens with it, before any newer typing', async () => {
  const first = openFinder()
  const live = await coEditing(first, 'one\ntwo\nolder\n')
  // Closed with that typing unconfirmed: the detached session keeps sending.
  first.view.unmount()
  server.down = true
  // Opened again meanwhile: it waits for the handover rather than opening
  // the file as it was, to be typed in without the older typing.
  const second = openFinder()
  await settle()
  assert.equal(second.editor(), undefined)
  assert.match(second.text(), /Opening file/)
  assert.deepEqual(server.reads, ['notes.txt'], 'the reopened file is not read yet')
  // The session gives up and hands the typing back; its save fails.
  live.onEnd({ mounted: false, pending: true, reason: 'closed', text: 'one\ntwo\nolder\n', base: 'one\ntwo\n' })
  // The reopened file opens with the older typing, to type on top of.
  assert.ok(await until(() => second.editor()?.props.value === 'one\ntwo\nolder\n'), 'opens with the older typing')
  second.editor().props.onChange('one\ntwo\nolder\nnewer\n')
  await settle()
  second.view.unmount()
  await settle()
  assert.equal(takeKeptTyping('project-1', 'notes.txt')?.content, 'one\ntwo\nolder\nnewer\n', 'nothing typed is lost')
})

test('kept typing that clashed with a newer save opens beside it for a choice, and saves nothing unasked', async () => {
  server.files['notes.txt'] = 'one\nTWO\n'
  const latest = { content: 'one\nTWO\n', revision: await revisionOf('one\nTWO\n') }
  const typing = { content: 'one\nmine\n', baseline: 'one\ntwo\n', revision: await revisionOf('one\ntwo\n'), typedFrom: null }
  const outcome = await keepTypingUntilSaved({
    sourceId: 'project-1', path: 'notes.txt', typing,
    save: async () => { throw Object.assign(new Error('This file changed elsewhere on the same lines.'), { code: 'file_changed', latest }) },
  })
  assert.equal(outcome, 'kept')
  const finder = openFinder()
  try {
    assert.ok(await until(() => finder.editor()?.props.value === 'one\nmine\n'), 'opens with the kept typing')
    assert.match(finder.text(), /This file changed elsewhere/)
    assert.ok(finder.button('Keep as a new file'))
    await new Promise(resolve => setTimeout(resolve, 900))
    assert.deepEqual(server.writes, [], 'nothing saves before the choice')
    finder.button('Load latest').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
  } finally { finder.view.unmount() }
  assert.equal(unloadAsks(), false)
})
