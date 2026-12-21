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
function fileSource(extra = {}) {
  const server = currentServer()
  return {
    ...extra,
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
      const current = server.files[path]
      if (current === undefined ? expected != null : await revisionOf(current) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      server.files[path] = content
      return json({ ok: true, revision: await revisionOf(content) })
    },
    invalidate: async () => {},
  }
}

const currentServer = () => server

beforeEach(() => {
  // Typing an earlier test left kept goes with it.
  takeKeptTyping('project-1', 'notes.txt')
  takeKeptTyping('project-1', 'other.txt')
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {}, key: () => null, length: 0 }
  server = { files: { 'notes.txt': 'one\ntwo\n', 'other.txt': 'other\n' }, reads: [], writes: [], down: false }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

function openFinder({ source = fileSource(), ...extra } = {}) {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: source, file: 'notes.txt', openFiles: ['notes.txt'], onOpenFile() {}, ...extra }
  const view = renderHook(next => ProjectFinder(next), props)
  const all = () => elementsOf(view.result.current)
  return {
    view,
    rerender: next => view.rerender({ ...props, ...next }),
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

// Typing a closed editor left, which clashed with a newer save of the same
// lines: kept for a choice beside that newer version.
async function keepClashedTyping(path = 'notes.txt', first = 'one') {
  server.files[path] = `${first}\nTWO\n`
  const latest = { content: `${first}\nTWO\n`, revision: await revisionOf(`${first}\nTWO\n`) }
  const typing = { content: `${first}\nmine\n`, baseline: `${first}\ntwo\n`, revision: await revisionOf(`${first}\ntwo\n`), typedFrom: null }
  const outcome = await keepTypingUntilSaved({
    sourceId: 'project-1', path, typing,
    save: async () => { throw Object.assign(new Error('This file changed elsewhere on the same lines.'), { code: 'file_changed', latest }) },
  })
  assert.equal(outcome, 'kept')
}

test('typing waiting for its choice saves nothing on Done or on leaving, and comes back with the choice', async () => {
  await keepClashedTyping()
  const first = openFinder()
  try {
    assert.ok(await until(() => first.editor()?.props.value === 'one\nmine\n'))
    assert.equal(first.editor().props.live, null, 'no co-editing session takes it in unasked')
    // Done neither saves it nor leaves it.
    first.button('Done').props.onClick()
    await new Promise(resolve => setTimeout(resolve, 900))
    await settle()
    assert.deepEqual(server.writes, [])
    assert.equal(first.editor()?.props.value, 'one\nmine\n')
    assert.match(first.text(), /This file changed elsewhere/)
  } finally { first.view.unmount() }
  // Back: the project is left without a choice. Nothing is written, and the
  // typing is kept, with its choice, while the page stays open.
  await new Promise(resolve => setTimeout(resolve, 900))
  assert.deepEqual(server.writes, [])
  assert.equal(server.files['notes.txt'], 'one\nTWO\n')
  assert.equal(unloadAsks(), true, 'closing the page still asks')
  // Opened again: the same typing, beside the same choice. Opening a file
  // shows it, as the project's tabs do.
  let second
  second = openFinder({ onOpenFile: path => second.rerender({ file: path, openFiles: ['notes.txt', path] }) })
  try {
    assert.ok(await until(() => second.editor()?.props.value === 'one\nmine\n'))
    assert.match(second.text(), /This file changed elsewhere/)
    await new Promise(resolve => setTimeout(resolve, 900))
    assert.deepEqual(server.writes, [])
    // Keep as a new file: the typing goes to a copy; the file keeps the newer save.
    second.button('Keep as a new file').props.onClick()
    assert.ok(await until(() => server.writes.length === 1))
    assert.match(server.writes[0].path, /^notes-draft-\d{6}\.txt$/)
    assert.equal(server.writes[0].content, 'one\nmine\n')
    assert.ok(await until(() => /notes-draft-\d{6}\.txt/.test(second.text())), 'the copy opens')
  } finally { second.view.unmount() }
  await settle()
  assert.equal(server.files['notes.txt'], 'one\nTWO\n')
  assert.equal(takeKeptTyping('project-1', 'notes.txt'), null)
  assert.equal(unloadAsks(), false)
})

test('typing waiting for its choice goes to another file and back unsaved, still waiting', async () => {
  await keepClashedTyping()
  const finder = openFinder({ openFiles: ['notes.txt', 'other.txt'] })
  try {
    assert.ok(await until(() => finder.editor()?.props.value === 'one\nmine\n'))
    finder.rerender({ file: 'other.txt' })
    await settle()
    await new Promise(resolve => setTimeout(resolve, 900))
    assert.deepEqual(server.writes, [], 'switching away saves nothing in the background')
    finder.rerender({ file: 'notes.txt' })
    assert.ok(await until(() => finder.editor()?.props.value === 'one\nmine\n'))
    assert.match(finder.text(), /This file changed elsewhere/)
    await new Promise(resolve => setTimeout(resolve, 900))
    assert.deepEqual(server.writes, [])
    // Load latest: the newer version, with nothing written.
    finder.button('Load latest').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
  } finally { finder.view.unmount() }
  await settle()
  assert.deepEqual(server.writes, [])
  assert.equal(unloadAsks(), false)
})

test('a newer version arriving while typing waits for its choice is offered beside it, never combined', async () => {
  await keepClashedTyping()
  // A project's server checks combined saves, so the typing would win the
  // lines both changed if it were combined.
  const source = fileSource({ liveSync: true, keepVersion: async () => ({ ok: true }) })
  const finder = openFinder({ source })
  try {
    assert.ok(await until(() => finder.editor()?.props.value === 'one\nmine\n'))
    await new Promise(resolve => setTimeout(resolve, 100))
    await settle()
    // Someone saves again.
    server.files['notes.txt'] = 'one\nTWO\nthree\n'
    const reads = server.reads.length
    globalThis.window.dispatchEvent(new CustomEvent('mobius:project-change', { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
    assert.ok(await until(() => server.reads.length > reads), 'the file is read again')
    await settle()
    await new Promise(resolve => setTimeout(resolve, 900))
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\nmine\n', 'not combined unasked')
    assert.deepEqual(server.writes, [])
    finder.button('Load latest').props.onClick()
    await settle()
  } finally { finder.view.unmount() }
  assert.equal(server.files['notes.txt'], 'one\nTWO\nthree\n')
  assert.deepEqual(server.writes, [])
})

// Someone else changed the project's file: the open project hears of it.
function fileChanged() {
  globalThis.window.dispatchEvent(new CustomEvent('mobius:project-change', { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
}
// A project's server checks combined saves: combined, the typing would win.
const checkingSource = () => fileSource({ liveSync: true, keepVersion: async () => ({ ok: true }) })

test('typing waiting for its choice still waits when its file is removed and comes back', async () => {
  await keepClashedTyping()
  const finder = openFinder({ source: checkingSource() })
  try {
    assert.ok(await until(() => finder.editor()?.props.value === 'one\nmine\n'))
    await new Promise(resolve => setTimeout(resolve, 100))
    await settle()
    delete server.files['notes.txt']
    fileChanged()
    assert.ok(await until(() => /removed elsewhere/.test(finder.text())), 'the card says the file is gone')
    // Back again, with other text on the line the typing changed.
    server.files['notes.txt'] = 'one\nTHEIRS\n'
    fileChanged()
    assert.ok(await until(() => /changed elsewhere/.test(finder.text())), 'the card offers it')
    await new Promise(resolve => setTimeout(resolve, 900))
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\nmine\n', 'not combined with it')
    assert.equal(finder.editor().props.live, null)
    assert.deepEqual(server.writes, [])
    finder.button('Load latest').props.onClick()
    await settle()
  } finally { finder.view.unmount() }
  assert.equal(server.files['notes.txt'], 'one\nTHEIRS\n')
  assert.deepEqual(server.writes, [])
})

test('typing waiting for its choice over a removed file is kept for that choice when the project is left', async () => {
  await keepClashedTyping()
  const first = openFinder({ source: checkingSource() })
  try {
    assert.ok(await until(() => first.editor()?.props.value === 'one\nmine\n'))
    await new Promise(resolve => setTimeout(resolve, 100))
    await settle()
    delete server.files['notes.txt']
    fileChanged()
    assert.ok(await until(() => /removed elsewhere/.test(first.text())))
  } finally { first.view.unmount() }
  await new Promise(resolve => setTimeout(resolve, 900))
  assert.deepEqual(server.writes, [])
  assert.equal(unloadAsks(), true, 'kept, and closing the page asks')
  // The file comes back before the project is opened again.
  server.files['notes.txt'] = 'one\nTHEIRS\n'
  const second = openFinder({ source: checkingSource() })
  try {
    assert.ok(await until(() => second.editor()?.props.value === 'one\nmine\n'))
    assert.ok(await until(() => /changed elsewhere/.test(second.text())), 'the card offers the file as it is now')
    await new Promise(resolve => setTimeout(resolve, 900))
    await settle()
    assert.equal(second.editor()?.props.value, 'one\nmine\n')
    assert.deepEqual(server.writes, [])
    second.button('Load latest').props.onClick()
    await settle()
  } finally { second.view.unmount() }
  await settle()
  assert.equal(server.files['notes.txt'], 'one\nTHEIRS\n')
  assert.deepEqual(server.writes, [])
  assert.equal(unloadAsks(), false)
})


test('Keep as a new file settles the copied typing at once: leaving while the copy\u2019s refresh is pending writes nothing to the original', async () => {
  await keepClashedTyping()
  // The result refresh after the copy never finishes before the project is left.
  const first = openFinder({ onSourceChanged: () => new Promise(() => {}) })
  try {
    assert.ok(await until(() => first.editor()?.props.value === 'one\nmine\n'))
    first.button('Keep as a new file').props.onClick()
    assert.ok(await until(() => server.writes.length === 1))
    assert.match(server.writes[0].path, /^notes-draft-\d{6}\.txt$/)
    await settle()
  } finally { first.view.unmount() }
  await new Promise(resolve => setTimeout(resolve, 2_500))
  await settle()
  assert.equal(server.writes.length, 1, 'only the copy was written')
  assert.equal(server.files['notes.txt'], 'one\nTWO\n', 'the newer save stands')
  assert.equal(takeKeptTyping('project-1', 'notes.txt'), null, 'the copy holds the typing; nothing is kept for the original')
  assert.equal(unloadAsks(), false)
})

test('Done and the save shortcut after Keep as a new file write nothing to the original while the copy\u2019s refresh is pending', async () => {
  await keepClashedTyping()
  const first = openFinder({ onSourceChanged: () => new Promise(() => {}) })
  try {
    assert.ok(await until(() => first.editor()?.props.value === 'one\nmine\n'))
    first.button('Keep as a new file').props.onClick()
    assert.ok(await until(() => server.writes.length === 1))
    await settle()
    // Still on the original, its choice card gone, the switch not done yet.
    first.button('Done')?.props.onClick()
    first.editor().props.onSave()
    await settle()
    // Typing added since still saves nothing to the original.
    first.editor().props.onChange('one\nmine\nmore\n')
    await settle()
    first.button('Done')?.props.onClick()
    first.editor().props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_200))
    await settle()
    assert.equal(server.writes.length, 1, 'only the copy was written')
    assert.equal(server.files['notes.txt'], 'one\nTWO\n', 'the newer save stands')
  } finally { first.view.unmount() }
})

test('typing added after Keep as a new file copied the draft keeps waiting for its choice when the project is left', async () => {
  await keepClashedTyping()
  const first = openFinder({ onSourceChanged: () => new Promise(() => {}) })
  try {
    assert.ok(await until(() => first.editor()?.props.value === 'one\nmine\n'))
    first.button('Keep as a new file').props.onClick()
    assert.ok(await until(() => server.writes.length === 1))
    await settle()
    // More typing, after the copy took its text, before the refresh settles.
    first.editor().props.onChange('one\nmine\nmore\n')
    await settle()
  } finally { first.view.unmount() }
  await new Promise(resolve => setTimeout(resolve, 2_500))
  await settle()
  assert.equal(server.writes.length, 1, 'nothing is written to the original')
  assert.equal(server.files['notes.txt'], 'one\nTWO\n')
  const kept = takeKeptTyping('project-1', 'notes.txt')
  assert.equal(kept?.content, 'one\nmine\nmore\n', 'the later typing is kept')
  assert.equal(kept?.latest?.content, 'one\nTWO\n', 'beside the version it clashed with, for a choice')
})

for (const done of [false, true]) {
  test(`a copy finishing after another file took its place settles only the file it copied${done ? ', with Done pressed there' : ''}`, async () => {
    await keepClashedTyping('notes.txt', 'one')
    await keepClashedTyping('other.txt', 'other')
    // The copy's write is held until the other file is shown.
    let release
    let copying = false
    const held = new Promise(resolve => { release = resolve })
    const plain = fileSource()
    const source = { ...plain, writeFile: async (path, ...rest) => {
      if (/-draft-/.test(path)) { copying = true; await held }
      return plain.writeFile(path, ...rest)
    } }
    const openFiles = ['notes.txt', 'other.txt']
    let finder
    // The project's tabs follow the Finder: opening a file shows it.
    finder = openFinder({ source, openFiles, onOpenFile: path => finder.rerender({ file: path, openFiles: [...openFiles, path] }) })
    const edits = path => finder.view.result.current && elementsOf(finder.view.result.current).find(element => element.props.label === `Edit ${path}`)
    try {
      assert.ok(await until(() => edits('notes.txt')?.props.value === 'one\nmine\n'))
      finder.button('Keep as a new file').props.onClick()
      assert.ok(await until(() => copying))
      finder.rerender({ file: 'other.txt' })
      assert.ok(await until(() => edits('other.txt')?.props.value === 'other\nmine\n'))
      assert.match(finder.text(), /changed elsewhere/, 'its own choice is offered')
      release()
      assert.ok(await until(() => server.files[server.writes[0]?.path] === 'one\nmine\n'), 'the copy is saved')
      await settle()
      if (done) {
        finder.button('Done')?.props.onClick()
        edits('other.txt').props.onSave()
      }
      await new Promise(resolve => setTimeout(resolve, 1_200))
      await settle()
      assert.equal(edits('other.txt')?.props.value, 'other\nmine\n', 'the other file stays shown, with its typing')
      assert.match(finder.text(), /changed elsewhere/, 'still waiting for its choice')
      assert.deepEqual(server.writes.map(write => write.path), [server.writes[0].path], 'only the copy was written')
      assert.equal(server.files['other.txt'], 'other\nTWO\n')
      assert.equal(server.files['notes.txt'], 'one\nTWO\n')
    } finally { finder.view.unmount() }
    await settle()
    assert.equal(takeKeptTyping('project-1', 'notes.txt'), null, 'the copied file\u2019s typing is settled by the copy')
    const kept = takeKeptTyping('project-1', 'other.txt')
    assert.equal(kept?.content, 'other\nmine\n', 'the other file\u2019s typing is kept')
    assert.equal(kept?.latest?.content, 'other\nTWO\n', 'still waiting for its choice')
  })
}

