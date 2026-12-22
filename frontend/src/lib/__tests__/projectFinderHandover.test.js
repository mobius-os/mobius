/* Co-edited typing the server has not confirmed yet (lib/liveDocument.js) is
   unsaved like any other: kept in this browser until it is confirmed or
   saved, however the editor lets go of its file (the project left, another
   file shown, the page gone). While its session or the save after it is
   still delivering it, the file waits to open, so newer typing is never made
   without it. Drives the real ProjectFinder hooks. (A plain text file: a
   Markdown preview needs a DOM this suite does not have.) */
import test, { after, afterEach, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { QUERY_SHIM, HOOK_SHIM, elementsOf, flush, shimHooksFor } from './componentHooksHarness.mjs'

const hooks = shimHooksFor({
  '/components/Projects/ProjectFinder.jsx?hooks': {
    './ProjectSearch.jsx': 'export function useProjectFileIndex() { return { data: null, isError: false } }',
    '../../hooks/useHistoryDismiss.jsx': 'export function useHistoryDismiss() { return { open() {}, close() {} } }',
  },
  '/hooks/useKeptFileDrafts.js': {},
})

const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx?hooks')
const { keptFileDraft } = await vite.ssrLoadModule('/src/lib/projectFileDrafts.js')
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

function memoryStorage() {
  const values = new Map()
  return {
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  }
}
const kept = (path = 'notes.txt') => keptFileDraft('project-1', path, { storage: globalThis.localStorage })?.content ?? null

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const revisionOf = async text => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
  byte => byte.toString(16).padStart(2, '0'),
).join('')

// The project's files on its server: what reads answer and what saves sent.
// `down` refuses saves; `hold`, a promise, keeps them on their way until then.
let server
function fileSource() {
  const own = server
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
      own.reads.push(path)
      const file = own.files[path]
      return file === undefined ? json({ detail: 'Not found' }, 404) : json({ content: file, revision: await revisionOf(file) })
    },
    writeFile: async (path, content, expected) => {
      own.writes.push({ path, content })
      await own.hold
      if (own.down) return json({ detail: 'Service unavailable' }, 503)
      if (await revisionOf(own.files[path]) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      own.files[path] = content
      return json({ ok: true, revision: await revisionOf(content) })
    },
    invalidate: async () => {},
  }
}

beforeEach(() => {
  globalThis.localStorage = memoryStorage()
  globalThis.localStorage.setItem('token', 'owner-token')
  server = { files: { 'notes.txt': 'one\ntwo\n', 'other.txt': 'other\n' }, reads: [], writes: [], down: false, hold: null }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

let opened
afterEach(() => opened.unmount())

function openFinder(extra) {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: fileSource(), file: 'notes.txt', openFiles: ['notes.txt', 'other.txt'], onOpenFile() {}, ...extra }
  const view = renderHook(next => ProjectFinder(next), props)
  opened = view
  const all = () => elementsOf(view.result.current)
  return {
    view,
    show: (file, more) => view.rerender({ ...props, file, ...more }),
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
// The caller plays the session from here, as CodeEditor would pass it on.
async function coEditing(finder, typed = 'one\ntwo\nmine\n') {
  assert.ok(await until(() => finder.button(' Edit')))
  finder.button(' Edit').props.onClick()
  await settle()
  const live = finder.editor().props.live
  live.onUp('one\ntwo\n')
  await settle()
  finder.editor().props.onChange(typed)
  live.onPending(true, 'one\ntwo\n')
  await settle()
  return live
}
const ended = (over = {}) => ({ mounted: false, pending: true, reason: 'closed', text: 'one\ntwo\nmine\n', base: 'one\ntwo\n', ...over })

// Ways an editor lets go of the file while its typing is unconfirmed.
const lettingGo = {
  'the project is left': finder => finder.view.unmount(),
  'another file is shown': finder => finder.show('other.txt'),
  'its tab closes': finder => finder.show('other.txt', { openFiles: ['other.txt'] }),
}

for (const [name, letGo] of Object.entries(lettingGo)) {
  test(`${name}: typing the session cannot deliver is saved, or stays kept in this browser`, async () => {
    for (const down of [false, true]) {
      server.files['notes.txt'] = 'one\ntwo\n'
      const finder = openFinder()
      const live = await coEditing(finder)
      server.down = down
      live.onDetach()
      letGo(finder)
      await settle()
      globalThis.window.dispatchEvent(new Event('pagehide'))
      assert.equal(kept(), 'one\ntwo\nmine\n', 'kept while the session still sends it')
      assert.deepEqual(server.writes, [], 'and sent by nothing else meanwhile')
      live.onEnd(ended())
      assert.ok(await until(() => server.writes.length > 0))
      if (down) {
        await settle()
        assert.equal(kept(), 'one\ntwo\nmine\n', 'the save failed: still kept')
      } else {
        assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n' && kept() === null), 'saved, and no longer kept')
      }
      finder.view.unmount()
      server.writes.length = 0
    }
  })

  test(`${name}: typing the session then confirms is let go of, and saved by nothing else`, async () => {
    const finder = openFinder()
    const live = await coEditing(finder)
    live.onDetach()
    letGo(finder)
    await settle()
    globalThis.window.dispatchEvent(new Event('pagehide'))
    assert.equal(kept(), 'one\ntwo\nmine\n')
    live.onEnd(ended({ pending: false, base: 'one\ntwo\nmine\n' }))
    assert.ok(await until(() => { globalThis.window.dispatchEvent(new Event('pagehide')); return kept() === null }))
    assert.deepEqual(server.writes, [])
  })
}

for (const down of [false, true]) {
  test(`typing the session hands back just before the project is left is ${down ? 'kept when its save fails' : 'saved'}`, async () => {
    const finder = openFinder()
    const live = await coEditing(finder)
    server.down = down
    // The project is left before the hand-back is taken in.
    live.onEnd(ended({ mounted: true, reason: 'refused' }))
    finder.view.unmount()
    assert.equal(kept(), 'one\ntwo\nmine\n')
    assert.ok(await until(() => server.writes.length > 0))
    await settle()
    if (down) assert.equal(kept(), 'one\ntwo\nmine\n')
    else assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n' && kept() === null))
  })
}

test('a page gone before the server confirms leaves the typing for a choice, saved on the version it was made on', async () => {
  const finder = openFinder()
  const live = await coEditing(finder)
  assert.equal(unloadAsks(), true, 'closing the page would lose it: the browser asks')
  live.onPending(false, null)
  await settle()
  assert.equal(unloadAsks(), false, 'confirmed: nothing to ask about')
  finder.editor().props.onChange('one\ntwo\nmine\nmore\n')
  live.onPending(true, 'one\ntwo\n')
  await settle()
  globalThis.window.dispatchEvent(new Event('pagehide'))
  // The page is discarded here: this editor and its session say nothing more.
  globalThis.window = Object.assign(new EventTarget(), { setTimeout, clearTimeout, setInterval, clearInterval })
  const again = openFinder()
  await until(() => again.editor())
  assert.equal(again.editor().props.value, 'one\ntwo\nmine\nmore\n')
  assert.equal(server.files['notes.txt'], 'one\ntwo\n')
  again.button('Save here').props.onClick()
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\nmore\n'))
  assert.equal(server.writes.length, 1, 'on its own version: nothing refused, nothing combined')
})

test('typing confirmed while its editor stays open is not written to browser storage on the way', async () => {
  const finder = openFinder()
  const live = await coEditing(finder)
  assert.equal(kept(), null)
  live.onPending(false, null)
  await settle()
  finder.view.unmount()
  assert.equal(kept(), null)
})

for (const [name, reopen] of Object.entries({
  'a project opened again': finder => { finder.view.unmount(); return openFinder() },
  'a file shown again': finder => { finder.show('other.txt'); finder.show('notes.txt'); return finder },
})) {
  test(`${name} waits for typing still on its way, so newer typing is never replaced by it`, async () => {
    const first = openFinder()
    const live = await coEditing(first, 'one\ntwo\nolder\n')
    live.onDetach()
    const again = reopen(first)
    await settle()
    assert.equal(again.editor(), undefined, 'not opened without it')
    const reads = server.reads.filter(path => path === 'notes.txt').length
    // The session gives up; the save after it is slow.
    let release
    server.hold = new Promise(resolve => { release = resolve })
    live.onEnd(ended({ text: 'one\ntwo\nolder\n' }))
    assert.ok(await until(() => server.writes.length === 1))
    await settle()
    assert.equal(server.reads.filter(path => path === 'notes.txt').length, reads, 'still waiting')
    release()
    assert.ok(await until(() => again.button(' Edit') || again.editor()))
    assert.equal(server.files['notes.txt'], 'one\ntwo\nolder\n')
    assert.equal(kept(), null)
    assert.equal(again.button('Save here'), undefined, 'delivered: nothing left to choose')
  })
}

test('a renamed file takes typing its session is still sending along, and what is handed back reaches the new name', async () => {
  let finder, live
  // Hears of the rename as a shared project does.
  const source = { ...fileSource(), liveSync: true }
  const onFilesMoved = (from, to) => { live.onDetach(); finder.show(to, { fileSource: source, openFiles: [to], onFilesMoved }) }
  finder = openFinder({ fileSource: source, onFilesMoved })
  live = await coEditing(finder)
  server.files['renamed.txt'] = server.files['notes.txt']
  delete server.files['notes.txt']
  globalThis.window.dispatchEvent(Object.assign(new Event('mobius:project-change'), {
    detail: { projectId: 'project-1', change: { path: 'renamed.txt', prior_path: 'notes.txt' } },
  }))
  assert.ok(await until(() => kept('renamed.txt') === 'one\ntwo\nmine\n'), 'kept under the new name')
  assert.equal(kept(), null)
  const read = await until(() => server.reads.includes('renamed.txt'))
  assert.equal(read, false, 'the renamed file waits too')
  assert.deepEqual(server.writes, [])
  live.onEnd(ended())
  assert.ok(await until(() => server.files['renamed.txt'] === 'one\ntwo\nmine\n' && kept('renamed.txt') === null))
  assert.equal(server.files['notes.txt'], undefined)
  assert.deepEqual(server.writes.map(write => write.path), ['renamed.txt'])
})

test('typing entered as co-editing ends, before what it hands back is taken in, stays', async () => {
  const finder = openFinder()
  const live = await coEditing(finder)
  live.onEnd(ended({ mounted: true, reason: 'refused' }))
  finder.editor().props.onChange('one\ntwo\nmine\nmore\n')
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\nmore\n'))
  assert.equal(finder.editor().props.value, 'one\ntwo\nmine\nmore\n')
})

test('Done, then Edit at once: the editor opens again only once the typing left is settled, which stays kept meanwhile', async () => {
  const finder = openFinder()
  const live = await coEditing(finder)
  finder.button('Done').props.onClick()
  await settle()
  live.onDetach()
  finder.button(' Edit').props.onClick()
  await settle()
  assert.equal(finder.editor(), undefined, 'no second session beside the first')
  // The file as it is on disk does not have the typing yet, and replaces nothing.
  globalThis.window.dispatchEvent(Object.assign(new Event('mobius:project-change'), {
    detail: { projectId: 'project-1', change: { path: 'notes.txt' } },
  }))
  await settle()
  globalThis.window.dispatchEvent(new Event('pagehide'))
  assert.equal(kept(), 'one\ntwo\nmine\n')
  live.onEnd(ended({ pending: false, text: 'one\ntwo\nmine\ntheirs\n', base: 'one\ntwo\nmine\ntheirs\n' }))
  assert.ok(await until(() => finder.editor()))
  assert.equal(finder.editor().props.value, 'one\ntwo\nmine\ntheirs\n')
  assert.deepEqual(server.writes, [])
})

for (const [name, letGo] of Object.entries(lettingGo)) {
  test(`${name} before the session came up: the typing is saved once, the ordinary way`, async () => {
    const finder = openFinder()
    assert.ok(await until(() => finder.button(' Edit')))
    finder.button(' Edit').props.onClick()
    await settle()
    const live = finder.editor().props.live
    finder.editor().props.onChange('one\ntwo\nmine\n')
    await settle()
    live.onDetach()
    letGo(finder)
    live.onEnd(ended())
    if (name === 'its tab closes') {
      // Closing a tab with typing not saved yet asks first: it is let go of.
      await settle()
      assert.deepEqual(server.writes, [])
      return
    }
    assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n' && kept() === null))
    await settle()
    assert.equal(server.writes.length, 1)
  })
}

test('Done before the server confirms: typing that comes back undelivered is open and unsaved again', async () => {
  const finder = openFinder()
  const live = await coEditing(finder)
  finder.button('Done').props.onClick()
  await settle()
  live.onDetach()
  server.down = true
  live.onEnd(ended())
  assert.ok(await until(() => finder.editor()?.props.value === 'one\ntwo\nmine\n'), 'open for typing again')
  server.down = false
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n'), 'and saves itself')
})
