/* The project file editor gives back typing it kept from before (a reload, a
   closed project, a phone discarding the tab), always for a choice, never
   saved by itself: kept by path alone, it may meet another file at that path
   now. On the version it was typed on: Save here, keep it as a new file, or
   discard it; beside a newer version: combine, keep it, or load the latest. A
   member's new role keeps the open file and its typing, and one who can no
   longer edit keeps the text to copy, with nothing sent. A rename, or a
   replacement by a file that is not text, never drops the typing or its
   choice, whether it is open then or opened after. A member who can no
   longer edit is never offered a recovery that writes. A file tab closed
   without saving forgets its typing. Closing the project gives its typing one
   strict save, which lands only on the unchanged file; otherwise the typing
   stays kept. (A plain text file:
   a Markdown preview needs a DOM this suite does not have.) */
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
  '/hooks/useKeptFileDrafts.js': {},
})

const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx?hooks')
const { fileDraftKeeper, keptFileDraft } = await vite.ssrLoadModule('/src/lib/projectFileDrafts.js')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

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

const listeners = () => ({ addEventListener() {}, removeEventListener() {} })
globalThis.window ??= globalThis
globalThis.document ??= { ...listeners(), hidden: false, visibilityState: 'visible' }
// The page's listeners, so a test can deliver a project change.
const windowListeners = new Map()
globalThis.window.addEventListener = (type, fn) => windowListeners.set(type, fn)
globalThis.window.removeEventListener = (type, fn) => { if (windowListeners.get(type) === fn) windowListeners.delete(type) }

const json = body => new Response(JSON.stringify(body), { headers: { 'content-type': 'application/json' } })

// The project's files on its server: what a read answers and what saves sent.
let server
function fileSource({ id = 'project-1', readOnly = false, liveSync = false } = {}) {
  return {
    id,
    readOnly,
    liveSync,
    changes: async () => json({ cursor: 1, changes: [] }),
    filesKey: path => ['projects', 'files', 'project-1', path],
    gitStatusKey: () => ['projects', 'git', 'project-1', 'status'],
    gitDiffKey: path => ['projects', 'git', 'project-1', 'diff', path],
    files: async () => json({ entries: [] }),
    gitStatus: async () => json({ available: false }),
    gitDiff: async () => json({ available: false }),
    readFile: async path => {
      server.reads.push(path)
      if (server.unavailable) return new Response(null, { status: 503 })
      const file = server.files[path]
      if (!file) return new Response(null, { status: 404 })
      // A file that is not text (bytes that are not UTF-8) comes back raw.
      if (file.bytes) return new Response(file.bytes, { headers: { 'content-type': 'application/octet-stream', etag: `"${file.revision}"` } })
      return json(file)
    },
    ...(readOnly ? {} : {
      writeFile: async (path, content, expected) => {
        server.writes.push({ path, content, expected })
        // A server that checks the revision a save names refuses a stale one.
        if (server.strict && expected !== undefined && expected !== (server.files[path]?.revision ?? null)) {
          return new Response(JSON.stringify({ detail: { code: 'file_revision_conflict', message: 'This file changed elsewhere.' } }), { status: 409, headers: { 'content-type': 'application/json' } })
        }
        server.files[path] = { content, revision: `r${server.writes.length + 1}` }
        return json(server.files[path])
      },
    }),
    invalidate: async () => {},
  }
}

beforeEach(() => {
  // The owner's browser, signed in.
  globalThis.localStorage = memoryStorage()
  globalThis.localStorage.setItem('token', 'owner-token')
  server = { files: { 'notes.txt': { content: 'one\ntwo\n', revision: 'r1' } }, reads: [], writes: [] }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

function openFinder(source = fileSource(), extra = {}) {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: source, file: 'notes.txt', openFiles: ['notes.txt'], onOpenFile() {}, ...extra }
  const view = renderHook(next => ProjectFinder(next), props)
  const all = () => elementsOf(view.result.current)
  return {
    view,
    all,
    rerender: next => view.rerender({ ...props, ...next }),
    editor: () => all().find(element => typeof element.props.onChange === 'function' && element.props.label === 'Edit notes.txt'),
    text: () => all().filter(element => typeof element.props.children === 'string').map(element => element.props.children).join('\n'),
    button: label => all().find(element => element.type === 'button' && [element.props.children].flat().includes(label)),
  }
}

function keepEarlierTyping(content, { baseline = 'one\ntwo\n', revision = 'r1', scope = 'project-1', path = 'notes.txt' } = {}) {
  const earlier = fileDraftKeeper(scope, { storage: () => globalThis.localStorage })
  earlier.note({ [path]: { content, baseline, revision } })
  earlier.flush()
}

const settle = async () => { for (let turn = 0; turn < 6; turn += 1) await flush() }

test('typing kept from before comes back on the unchanged file for a choice, and saves once Save here says it belongs', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  const finder = openFinder()
  try {
    await settle()
    assert.equal(finder.editor().props.value, 'one\ntwo\nmine\n')
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    assert.doesNotMatch(finder.text(), /changed since/)
    assert.ok(finder.button('Keep as a new file'))
    assert.ok(finder.button('Discard'))
    await new Promise(resolve => setTimeout(resolve, 800))
    await settle()
    assert.deepEqual(server.writes, [], 'nothing saves before the choice')
    finder.button('Save here').props.onClick()
    await new Promise(resolve => setTimeout(resolve, 800))
    await settle()
    assert.deepEqual(server.writes.map(({ content, expected }) => ({ content, expected })), [{ content: 'one\ntwo\nmine\n', expected: 'r1' }])
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null, 'saved, so no longer kept')
  } finally { finder.view.unmount() }
})

test('Keep as a new file on restored typing: Done and the save shortcut write nothing to the original while the copy\u2019s refresh is pending', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  // The result refresh after the copy never finishes.
  const finder = openFinder(fileSource(), { onSourceChanged: () => new Promise(() => {}) })
  try {
    await settle()
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    finder.button('Keep as a new file').props.onClick()
    await settle()
    assert.equal(server.writes.length, 1)
    assert.match(server.writes[0].path, /^notes-draft-\d{6}\.txt$/)
    // Still on the original, its card gone, the switch not done yet.
    finder.button('Done')?.props.onClick()
    finder.editor().props.onSave()
    finder.editor().props.onChange('one\ntwo\nmine\nmore\n')
    await settle()
    finder.button('Done')?.props.onClick()
    finder.editor().props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes.map(write => write.path), [server.writes[0].path], 'only the copy was written')
    assert.equal(server.files['notes.txt'].content, 'one\ntwo\n')
  } finally { finder.view.unmount() }
})

test('typing kept under a name no file has any more is listed, and opens to keep as a new file, never written there', async () => {
  // Kept for notes.txt, which was then moved to a long name while the
  // storage was full: the copy could not follow and stays under notes.txt.
  keepEarlierTyping('one\ntwo\nmine\n')
  const moved = `deep/${'n'.repeat(1_070)}.txt`
  server.files[moved] = server.files['notes.txt']
  delete server.files['notes.txt']
  // A Finder page of its own (a shared project): the tree is beside the file.
  const finder = openFinder(fileSource(), { file: null, openFiles: undefined, onOpenFile: undefined })
  try {
    await settle()
    assert.match(finder.text(), /Unsaved typing kept in this browser/)
    finder.button('notes.txt').props.onClick()
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\ntwo\nmine\n')
    assert.match(finder.text(), /This file was removed elsewhere/)
    finder.editor().props.onSave()
    finder.button('Done')?.props.onClick()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes, [], 'nothing recreates the old name unasked')
    finder.button('Keep as a new file').props.onClick()
    await settle()
    assert.equal(server.writes.length, 1)
    assert.match(server.writes[0].path, /^notes-draft-\d{6}\.txt$/)
    assert.equal(server.writes[0].content, 'one\ntwo\nmine\n')
  } finally { finder.view.unmount() }
})

test('typing kept for a file moved away meets a new file with the same text at that name, and is never saved into it unasked', async () => {
  // Kept for notes.txt, which was then moved elsewhere (a move this browser
  // never saw); a new notes.txt holds the very text the typing began from.
  keepEarlierTyping('one\ntwo\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntwo\n', revision: 'r9' }
  const finder = openFinder()
  try {
    await settle()
    assert.equal(finder.editor().props.value, 'one\ntwo\nmine\n')
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    finder.editor().props.onSave()
    finder.button('Done')?.props.onClick()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes, [])
    // Theirs to copy or keep: Discard leaves the new file as it is.
    finder.button('Discard').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
    assert.deepEqual(server.writes, [])
    assert.equal(server.files['notes.txt'].content, 'one\ntwo\n')
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null, 'discarded, so no longer kept')
  } finally { finder.view.unmount() }
})

test('typing kept from before waits beside a newer version, and Combine takes both', async () => {
  keepEarlierTyping('one\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntwo\nthree\n', revision: 'r2' }
  const finder = openFinder()
  try {
    await settle()
    assert.equal(finder.editor().props.value, 'one\nmine\n')
    assert.equal(finder.editor().props.live, null, 'no co-editing session combines it unasked')
    assert.match(finder.text(), /This file changed since your unsaved typing/)
    assert.ok(finder.button('Keep as a new file'))
    assert.ok(finder.button('Load latest'))
    await new Promise(resolve => setTimeout(resolve, 800))
    assert.deepEqual(server.writes, [], 'nothing saves before the choice')
    finder.button('Combine').props.onClick()
    assert.equal(finder.editor().props.value, 'one\nmine\nthree\n')
    // It saves itself like any typing, on the newer version.
    await new Promise(resolve => setTimeout(resolve, 800))
    await settle()
    assert.deepEqual(server.writes.map(({ content, expected }) => ({ content, expected })), [{ content: 'one\nmine\nthree\n', expected: 'r2' }])
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null, 'saved, so no longer kept')
  } finally { finder.view.unmount() }
})

test('Load latest drops typing kept from before', async () => {
  keepEarlierTyping('one\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntheirs\n', revision: 'r2' }
  const finder = openFinder()
  try {
    await settle()
    assert.equal(finder.button('Combine'), undefined, 'the same lines changed: nothing to combine')
    finder.button('Load latest').props.onClick()
    await settle()
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null)
  } finally { finder.view.unmount() }
})

test('another project’s kept typing never opens here', async () => {
  keepEarlierTyping('one\ntwo\nmine\n', { scope: 'project-2' })
  const finder = openFinder()
  try {
    await settle()
    assert.equal(finder.editor(), undefined)
    assert.doesNotMatch(finder.text(), /Restored/)
  } finally { finder.view.unmount() }
})

test('a member’s new role keeps the open file’s typing; one who can no longer edit can copy it, and nothing is sent', async () => {
  keepEarlierTyping('one\ntwo\nmine\n', { scope: 'member:project-1' })
  const finder = openFinder(fileSource({ id: 'member:project-1' }))
  try {
    await settle()
    finder.editor().props.onChange('one\ntwo\nmine, more\n')
    const reads = server.reads.length
    // The owner makes them a viewer while they type.
    finder.rerender({ fileSource: fileSource({ id: 'member:project-1', readOnly: true }) })
    await settle()
    assert.equal(server.reads.length, reads, 'the open file is not read again over the typing')
    assert.equal(finder.editor().props.value, 'one\ntwo\nmine, more\n')
    assert.match(finder.text(), /You can no longer edit this file/)
    assert.equal(finder.button('Done'), undefined)
    // Past the autosave pause and the pause before typing is kept.
    await new Promise(resolve => setTimeout(resolve, 1_100))
    assert.deepEqual(server.writes, [])
    await settle()
    assert.equal(keptFileDraft('member:project-1', 'notes.txt', { storage: globalThis.localStorage })?.content, 'one\ntwo\nmine, more\n')
    const copied = []
    Object.defineProperty(globalThis.navigator, 'clipboard', { value: { writeText: async text => { copied.push(text) } }, configurable: true })
    await finder.button('Copy').props.onClick()
    assert.deepEqual(copied, ['one\ntwo\nmine, more\n'])
    assert.ok(finder.button('Copied'))
    finder.button('Discard').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
    assert.equal(keptFileDraft('member:project-1', 'notes.txt', { storage: globalThis.localStorage }), null)
  } finally { finder.view.unmount() }
})

test('a reopened draft waiting for its choice keeps waiting when someone saves again, beside the newest version', async () => {
  keepEarlierTyping('one\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntwo\nthree\n', revision: 'r2' }
  const finder = openFinder(fileSource({ liveSync: true }))
  try {
    await settle()
    assert.ok(finder.button('Combine'))
    server.files['notes.txt'] = { content: 'one\ntwo\nthree\nfour\n', revision: 'r3' }
    windowListeners.get('mobius:project-change')({ detail: { projectId: 'project-1', change: { path: 'notes.txt' } } })
    await settle()
    assert.equal(finder.editor().props.value, 'one\nmine\n', 'not combined unasked')
    finder.button('Combine').props.onClick()
    assert.equal(finder.editor().props.value, 'one\nmine\nthree\nfour\n')
    assert.deepEqual(server.writes, [])
  } finally { finder.view.unmount() }
})

test('switching from a file with typing to one with kept typing leaves the other file’s kept typing alone', async () => {
  server.files['b.txt'] = { content: 'bee\n', revision: 'rb' }
  const earlier = fileDraftKeeper('project-1', { storage: () => globalThis.localStorage })
  earlier.note({
    'notes.txt': { content: 'one\ntwo\nmine\n', baseline: 'one\ntwo\n', revision: 'r1' },
    'b.txt': { content: 'bee\nkept\n', baseline: 'bee\n', revision: 'rb' },
  })
  earlier.flush()
  const finder = openFinder()
  try {
    finder.rerender({ openFiles: ['notes.txt', 'b.txt'] })
    await settle()
    finder.editor().props.onChange('one\ntwo\nmine, more\n')
    finder.rerender({ openFiles: ['notes.txt', 'b.txt'], file: 'b.txt' })
    await settle()
    const editorB = finder.all().find(element => element.props.label === 'Edit b.txt')
    assert.equal(editorB?.props.value, 'bee\nkept\n', 'b.txt comes back with its own kept typing')
    assert.equal(keptFileDraft('project-1', 'b.txt', { storage: globalThis.localStorage })?.content, 'bee\nkept\n')
  } finally { finder.view.unmount() }
})

for (const closing of ['the file tab, without saving', 'the project']) {
  test(`typing in the last open file, then closing ${closing}`, async () => {
    const discardRef = { current: null }
    const finder = openFinder(fileSource(), { discardRef })
    const kept = () => keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content ?? null
    try {
      await settle()
      finder.button(' Edit').props.onClick()
      await settle()
      finder.editor().props.onChange('one\ntwo\nmine\n')
      await settle()
      finder.editor().props.onChange('one\ntwo\nmine, more\n')
      await settle()
      assert.equal(kept(), 'one\ntwo\nmine\n', 'typing is kept as it goes')
      // Closing the last file tab takes the editor away with it, before it
      // sees the tab go: the workspace discards the typing first.
      if (closing !== 'the project') discardRef.current('notes.txt')
    } finally { finder.view.unmount() }
    if (closing === 'the project') {
      assert.equal(kept(), 'one\ntwo\nmine, more\n', 'a closed project keeps its last typing until it saves')
      await settle()
      // One strict save of the last typing, on the version it was typed on.
      assert.deepEqual(server.writes.map(({ content, expected }) => ({ content, expected })), [{ content: 'one\ntwo\nmine, more\n', expected: 'r1' }])
      assert.equal(kept(), null, 'saved, so no longer kept')
    } else {
      assert.equal(kept(), null, 'what the owner discarded is not kept to come back')
      const reopened = openFinder()
      try {
        await settle()
        assert.equal(reopened.editor(), undefined, 'the file opens as saved, not editing restored typing')
        assert.doesNotMatch(reopened.text(), /Restored typing/)
        await new Promise(resolve => setTimeout(resolve, 800))
        assert.deepEqual(server.writes, [])
      } finally { reopened.view.unmount() }
    }
  })
}

test('Done and Save leave a reopened draft waiting for its choice', async () => {
  keepEarlierTyping('one\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntwo\nthree\n', revision: 'r2' }
  const finder = openFinder()
  try {
    await settle()
    finder.button('Done')?.props.onClick()
    finder.editor().props.onSave()
    await settle()
    assert.deepEqual(server.writes, [], 'not combined unasked')
    assert.ok(finder.button('Combine'))
  } finally { finder.view.unmount() }
})

const projectChange = change => windowListeners.get('mobius:project-change')({ detail: { projectId: 'project-1', change } })

test('Combine takes in typing entered after the choice appeared', async () => {
  keepEarlierTyping('one\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntwo\nthree\n', revision: 'r2' }
  const finder = openFinder()
  try {
    await settle()
    // A line neither side changed, typed while the card is open.
    finder.editor().props.onChange('zero\none\nmine\n')
    finder.button('Combine').props.onClick()
    assert.equal(finder.editor().props.value, 'zero\none\nmine\nthree\n')
  } finally { finder.view.unmount() }
})

test('Combine combines nothing once later typing changed the same lines as the newer version', async () => {
  keepEarlierTyping('one\nmine\nthree\n', { baseline: 'one\ntwo\nthree\n' })
  server.files['notes.txt'] = { content: 'one\ntwo\ntheirs\n', revision: 'r2' }
  const finder = openFinder()
  try {
    await settle()
    assert.ok(finder.button('Combine'))
    finder.editor().props.onChange('one\nmine\nmy three\n')
    finder.button('Combine').props.onClick()
    assert.equal(finder.editor().props.value, 'one\nmine\nmy three\n')
    assert.equal(finder.button('Combine'), undefined)
    assert.match(finder.text(), /The same lines changed since/)
    await new Promise(resolve => setTimeout(resolve, 800))
    assert.deepEqual(server.writes, [])
  } finally { finder.view.unmount() }
})

test('a file replaced by one that is not text keeps the typing, unsaved and kept, until a choice', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  const finder = openFinder(fileSource({ liveSync: true }))
  try {
    await settle()
    assert.equal(finder.editor().props.value, 'one\ntwo\nmine\n')
    server.files['notes.txt'] = { bytes: new Uint8Array([0xff, 0xfe, 0x00]), revision: 'b1' }
    projectChange({ path: 'notes.txt' })
    await settle()
    assert.equal(finder.editor().props.value, 'one\ntwo\nmine\n')
    assert.match(finder.text(), /This file was replaced elsewhere/)
    assert.ok(finder.button('Keep as a new file'))
    finder.editor().props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes, [], 'nothing is saved into the replaced file')
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content, 'one\ntwo\nmine\n')
    // Load latest is the discard: the typing goes, and its kept copy.
    finder.button('Load latest').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null)
  } finally { finder.view.unmount() }
})

test('a reopened draft renamed elsewhere keeps waiting for its choice at its new name, with nothing written', async () => {
  keepEarlierTyping('one\nmine\n')
  server.files['notes.txt'] = { content: 'one\ntwo\nthree\n', revision: 'r2' }
  let finder
  const onFilesMoved = (from, to) => finder.rerender({ file: to, openFiles: [to], onFilesMoved })
  finder = openFinder(fileSource({ liveSync: true }), { onFilesMoved })
  try {
    await settle()
    assert.ok(finder.button('Combine'))
    server.files['renamed.txt'] = server.files['notes.txt']
    delete server.files['notes.txt']
    projectChange({ path: 'renamed.txt', prior_path: 'notes.txt' })
    await settle()
    const editor = finder.all().find(element => element.props.label === 'Edit renamed.txt')
    assert.equal(editor?.props.value, 'one\nmine\n')
    assert.match(finder.text(), /This file changed since your unsaved typing/)
    assert.ok(finder.button('Combine'))
    await new Promise(resolve => setTimeout(resolve, 800))
    await settle()
    assert.deepEqual(server.writes, [], 'not combined or saved unasked')
  } finally { finder.view.unmount() }
})

test('typing kept for a file since replaced by one that is not text opens beside the same choice, and saves nothing', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  server.files['notes.txt'] = { bytes: new Uint8Array([0xff, 0xfe, 0x00]), revision: 'b1' }
  const finder = openFinder()
  try {
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\ntwo\nmine\n')
    assert.match(finder.text(), /This file was replaced elsewhere/)
    assert.ok(finder.button('Keep as a new file'))
    assert.ok(finder.button('Load latest'))
    finder.editor().props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes, [])
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content, 'one\ntwo\nmine\n')
  } finally { finder.view.unmount() }
})

test('Load latest on a replaced file keeps the typing and its choice until the latest version can be read', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  server.files['notes.txt'] = { bytes: new Uint8Array([0xff, 0xfe, 0x00]), revision: 'b1' }
  const finder = openFinder()
  try {
    await settle()
    server.unavailable = true
    finder.button('Load latest').props.onClick()
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\ntwo\nmine\n', 'the typing stays')
    assert.match(finder.text(), /This file was replaced elsewhere/)
    assert.match(finder.text(), /Couldn’t load the latest version/)
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content, 'one\ntwo\nmine\n')
    // Read again once the server answers: the typing goes only now.
    server.unavailable = false
    finder.button('Load latest').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
    assert.doesNotMatch(finder.text(), /replaced elsewhere/)
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null)
  } finally { finder.view.unmount() }
})

test('a viewer’s kept typing beside a newer version offers Copy and Discard, never a recovery that writes', async () => {
  keepEarlierTyping('one\nmine\n', { scope: 'member:project-1' })
  server.files['notes.txt'] = { content: 'one\ntwo\nthree\n', revision: 'r2' }
  const finder = openFinder(fileSource({ id: 'member:project-1', readOnly: true }))
  try {
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\nmine\n')
    assert.match(finder.text(), /You can no longer edit this file/)
    assert.ok(finder.button('Copy'))
    assert.ok(finder.button('Discard'))
    assert.equal(finder.button('Keep as a new file'), undefined)
    assert.equal(finder.button('Combine'), undefined)
    finder.button('Discard').props.onClick()
    await settle()
    assert.equal(finder.editor(), undefined)
    assert.deepEqual(server.writes, [])
  } finally { finder.view.unmount() }
})

test('a rename whose new typing the size bound refuses keeps the copy kept before, which reopening the renamed file finds', async () => {
  // Kept from before at the old name, and another file's large draft.
  keepEarlierTyping(`one\ntwo\n${'k'.repeat(100_000)}\n`)
  const other = fileDraftKeeper('project-1', { storage: () => globalThis.localStorage })
  other.note({ 'big.txt': { content: 'o'.repeat(820_000), baseline: '', revision: 'r1' } })
  other.flush()
  let finder
  const onFilesMoved = (from, to) => finder.rerender({ file: to, openFiles: [to], onFilesMoved })
  // A save that has not answered yet: the typing stays unsaved through the rename.
  const source = { ...fileSource({ liveSync: true }), writeFile: () => new Promise(() => {}) }
  finder = openFinder(source, { onFilesMoved })
  try {
    await settle()
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    // More typing than fits beside the other draft (yet under the editor's
    // large-file view), then a rename elsewhere.
    finder.editor().props.onChange(`one\ntwo\n${'n'.repeat(190_000)}\n`)
    await settle()
    server.files['renamed.txt'] = server.files['notes.txt']
    delete server.files['notes.txt']
    projectChange({ path: 'renamed.txt', prior_path: 'notes.txt' })
    await settle()
    const renamed = () => finder.all().find(element => element.props.label === 'Edit renamed.txt')
    for (let turn = 0; turn < 200 && !renamed(); turn += 1) await flush()
    assert.equal(renamed()?.props.value, `one\ntwo\n${'n'.repeat(190_000)}\n`)
  } finally { finder.view.unmount() }
  const kept = keptFileDraft('project-1', 'renamed.txt', { storage: globalThis.localStorage })
  assert.equal(kept?.content, `one\ntwo\n${'k'.repeat(100_000)}\n`)
  assert.equal(keptFileDraft('project-1', 'big.txt', { storage: globalThis.localStorage })?.content, 'o'.repeat(820_000))
  // Reopening the renamed file gives that typing back.
  const reopened = openFinder(fileSource(), { file: 'renamed.txt', openFiles: ['renamed.txt'] })
  try {
    await settle()
    const editor = reopened.all().find(element => element.props.label === 'Edit renamed.txt')
    assert.equal(editor?.props.value, `one\ntwo\n${'k'.repeat(100_000)}\n`)
    assert.match(reopened.text(), /Restored typing that hasn’t saved/)
  } finally { reopened.view.unmount() }
})

// A source whose Keep as a new file write waits until `release()`.
function heldCopySource(options) {
  const source = fileSource(options)
  let release
  const held = new Promise(resolve => { release = resolve })
  const state = { copying: false, release: () => release() }
  const write = source.writeFile
  source.writeFile = async (path, ...rest) => {
    if (/-draft-/.test(path)) { state.copying = true; await held }
    return write(path, ...rest)
  }
  return { source, state }
}

test('a member\u2019s new role while Keep as a new file\u2019s refresh is pending keeps the copy\u2019s hold: nothing writes the original', async () => {
  keepEarlierTyping('one\ntwo\nmine\n', { scope: 'member:project-1' })
  const finder = openFinder(fileSource({ id: 'member:project-1' }), { onSourceChanged: () => new Promise(() => {}) })
  try {
    await settle()
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    finder.button('Keep as a new file').props.onClick()
    await settle()
    assert.equal(server.writes.length, 1)
    // The owner makes the invited editor a maintainer, on the same file.
    finder.rerender({ fileSource: fileSource({ id: 'member:project-1' }) })
    await settle()
    finder.button('Done')?.props.onClick()
    finder.editor().props.onSave()
    finder.editor().props.onChange('one\ntwo\nmine\nmore\n')
    await settle()
    finder.button('Done')?.props.onClick()
    finder.editor().props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes.map(write => write.path), [server.writes[0].path], 'only the copy was written')
    assert.equal(server.files['notes.txt'].content, 'one\ntwo\n')
  } finally { finder.view.unmount() }
})

test('typing added while Keep as a new file saves stays kept in this browser once the copy lands; only the copied text is let go', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  const { source, state } = heldCopySource()
  const finder = openFinder(source, { onSourceChanged: () => new Promise(() => {}) })
  const kept = () => keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content ?? null
  try {
    await settle()
    finder.button('Keep as a new file').props.onClick()
    await settle()
    assert.ok(state.copying)
    // More typing while the copy is being written, past the pause after
    // which typing is kept.
    finder.editor().props.onChange('one\ntwo\nmine\nnewer\n')
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.equal(kept(), 'one\ntwo\nmine\nnewer\n')
    state.release()
    await settle()
    assert.match(server.writes[0].path, /^notes-draft-\d{6}\.txt$/)
    assert.equal(server.writes[0].content, 'one\ntwo\nmine\n')
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.equal(kept(), 'one\ntwo\nmine\nnewer\n', 'the newer typing is still kept')
  } finally { finder.view.unmount() }
  assert.equal(kept(), 'one\ntwo\nmine\nnewer\n', 'and kept after the editor closes')
  assert.deepEqual(server.writes.map(write => write.content), ['one\ntwo\nmine\n'], 'only the copy was written')
})

test('typing the copy holds all of is let go from this browser once the copy lands', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  const finder = openFinder(fileSource(), { onSourceChanged: () => new Promise(() => {}) })
  try {
    await settle()
    finder.button('Keep as a new file').props.onClick()
    await settle()
    assert.equal(server.writes.length, 1)
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null)
  } finally { finder.view.unmount() }
  assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null)
})

test('typing reopened for a removed file keeps waiting for its choice when the file is read missing again and another file appears there', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  delete server.files['notes.txt']
  const finder = openFinder(fileSource({ liveSync: true }))
  try {
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\ntwo\nmine\n')
    assert.match(finder.text(), /This file was removed elsewhere/)
    // Read again, still missing.
    projectChange({ path: 'notes.txt' })
    await settle()
    assert.match(finder.text(), /This file was removed elsewhere/)
    // Another file appears at that name, whose lines the typing could
    // combine with.
    server.files['notes.txt'] = { content: 'zero\none\ntwo\n', revision: 'r9' }
    projectChange({ path: 'notes.txt' })
    await settle()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.equal(finder.editor()?.props.value, 'one\ntwo\nmine\n', 'not combined unasked')
    assert.match(finder.text(), /This file changed since your unsaved typing/)
    assert.deepEqual(server.writes, [], 'nothing is written into the new file')
    finder.button('Done')?.props.onClick()
    finder.editor().props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes, [])
  } finally { finder.view.unmount() }
})

test('a copy finishing after another file took its place settles only the file it copied: the other keeps its typing and its choice', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  server.files['other.txt'] = { content: 'other\n', revision: 'o1' }
  keepEarlierTyping('other\nyours\n', { path: 'other.txt', baseline: 'other\n', revision: 'o1' })
  const { source, state } = heldCopySource()
  const openFiles = ['notes.txt', 'other.txt']
  let finder
  // The project's tabs follow the Finder: opening a file shows it.
  finder = openFinder(source, { openFiles, onOpenFile: path => finder.rerender({ file: path, openFiles: [...openFiles, path] }) })
  const edits = path => finder.all().find(element => typeof element.props.onChange === 'function' && element.props.label === `Edit ${path}`)
  try {
    await settle()
    finder.button('Keep as a new file').props.onClick()
    await settle()
    assert.ok(state.copying)
    finder.rerender({ file: 'other.txt' })
    await settle()
    assert.equal(edits('other.txt')?.props.value, 'other\nyours\n')
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    state.release()
    await settle()
    finder.button('Done')?.props.onClick()
    edits('other.txt').props.onSave()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.equal(edits('other.txt')?.props.value, 'other\nyours\n', 'the other file stays shown, with its typing')
    assert.match(finder.text(), /Restored typing that hasn’t saved/, 'and its choice')
    assert.deepEqual(server.writes.map(write => write.content), ['one\ntwo\nmine\n'], 'only the copy was written')
    assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage }), null, 'the copied typing is let go')
    assert.equal(keptFileDraft('project-1', 'other.txt', { storage: globalThis.localStorage })?.content, 'other\nyours\n')
  } finally { finder.view.unmount() }
})

test('closing the project when its file changed elsewhere writes nothing over it: the typing stays kept for its choice', async () => {
  server.strict = true
  const finder = openFinder()
  const kept = () => keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content ?? null
  try {
    await settle()
    finder.button(' Edit').props.onClick()
    await settle()
    finder.editor().props.onChange('one\ntwo\nmine\n')
    await settle()
    // Someone else saves the file before this typing's own save.
    server.files['notes.txt'] = { content: 'one\nTWO\n', revision: 'r9' }
  } finally { finder.view.unmount() }
  for (let turn = 0; turn < 10; turn += 1) await flush()
  await new Promise(resolve => setTimeout(resolve, 800))
  await settle()
  // Tried once, refused, never retried or combined.
  assert.deepEqual(server.writes.map(({ content, expected }) => ({ content, expected })), [{ content: 'one\ntwo\nmine\n', expected: 'r1' }])
  assert.equal(server.files['notes.txt'].content, 'one\nTWO\n')
  assert.equal(kept(), 'one\ntwo\nmine\n')
  // Opening the file again offers it beside the newer version.
  const reopened = openFinder()
  try {
    await settle()
    assert.equal(reopened.editor()?.props.value, 'one\ntwo\nmine\n')
    assert.match(reopened.text(), /changed since/)
  } finally { reopened.view.unmount() }
})

test('closing the project saves nothing for typing still waiting for its choice', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  const finder = openFinder()
  try {
    await settle()
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
  } finally { finder.view.unmount() }
  await settle()
  assert.deepEqual(server.writes, [])
  assert.equal(keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content, 'one\ntwo\nmine\n')
})

test('until the next tab\u2019s file loads, nothing edits or saves the restored draft under its name', async () => {
  keepEarlierTyping('one\ntwo\nmine\n')
  // Same contents as notes.txt, so a save at notes.txt's revision would pass
  // the server's check: revisions name contents, not paths.
  server.files['other.txt'] = { content: 'one\ntwo\n', revision: 'r1' }
  const source = fileSource()
  const readFile = source.readFile
  let release = null
  source.readFile = path => (path === 'other.txt' && !release
    ? new Promise(resolve => { release = () => resolve(readFile(path)) })
    : readFile(path))
  const finder = openFinder(source)
  try {
    finder.rerender({ openFiles: ['notes.txt', 'other.txt'] })
    await settle()
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    finder.rerender({ openFiles: ['notes.txt', 'other.txt'], file: 'other.txt' })
    await settle()
    assert.ok(release, 'other.txt is still loading')
    assert.equal(finder.button(' Edit'), undefined, 'no Edit on text that is not this file\u2019s')
    finder.editor()?.props.onSave()
    finder.button('Done')?.props.onClick()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes, [])

    release()
    await settle()
    finder.button(' Edit').props.onClick()
    await settle()
    assert.equal(finder.all().find(element => element.props.label === 'Edit other.txt')?.props.value, 'one\ntwo\n')
    finder.all().find(element => element.props.label === 'Edit other.txt').props.onChange('one\ntwo\nother\n')
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
    assert.deepEqual(server.writes.map(({ path, content }) => [path, content]), [['other.txt', 'one\ntwo\nother\n']])
    assert.equal(server.files['notes.txt'].content, 'one\ntwo\n')
  } finally { finder.view.unmount() }
})

test('switching away from a reopened draft whose newer text cannot fit keeps its earlier copy, and saves neither anywhere', async () => {
  // Kept from before, and another file's large draft that leaves too little
  // room for more of it.
  const earlier = `one\ntwo\n${'k'.repeat(100_000)}\n`
  keepEarlierTyping(earlier)
  const large = fileDraftKeeper('project-1', { storage: () => globalThis.localStorage })
  large.note({ 'big.txt': { content: 'o'.repeat(820_000), baseline: '', revision: 'r1' } })
  large.flush()
  server.files['other.txt'] = { content: 'one\ntwo\n', revision: 'r1' }
  const keptNow = () => keptFileDraft('project-1', 'notes.txt', { storage: globalThis.localStorage })?.content
  // Every moment storage lets a copy of notes.txt go, not only the end.
  const remove = globalThis.localStorage.removeItem
  const gone = []
  globalThis.localStorage.removeItem = key => { remove(key); if (keptNow() !== earlier) gone.push(key) }
  const source = fileSource()
  const readFile = source.readFile
  let release = null
  source.readFile = path => (path === 'other.txt'
    ? new Promise(resolve => { release = () => resolve(readFile(path)) })
    : readFile(path))
  const openFiles = ['notes.txt', 'other.txt']
  const finder = openFinder(source, { openFiles })
  const newer = `one\ntwo\n${'n'.repeat(190_000)}\n`
  try {
    await settle()
    assert.match(finder.text(), /Restored typing that hasn’t saved/)
    finder.editor().props.onChange(newer)
    await settle()
    // Away with its choice still open, while other.txt is slow to load.
    finder.rerender({ openFiles, file: 'other.txt' })
    await settle()
    assert.equal(keptNow(), earlier, 'kept while the next file loads')
    release()
    await settle()
    assert.equal(keptNow(), earlier, 'kept once it has loaded')
    // And back: this page still holds the newer text.
    finder.rerender({ openFiles, file: 'notes.txt' })
    await settle()
    assert.equal(finder.editor()?.props.value, newer)
    finder.rerender({ openFiles, file: 'other.txt' })
    await settle()
  } finally { finder.view.unmount() }
  assert.deepEqual(gone, [])
  assert.deepEqual(server.writes, [])
  // The project closed and opened again: the earlier copy comes back.
  const reopened = openFinder(fileSource())
  try {
    await settle()
    assert.equal(reopened.editor()?.props.value, earlier)
    assert.match(reopened.text(), /Restored typing that hasn’t saved/)
  } finally { reopened.view.unmount() }
})

test('typing reopened on lines a co-editing session still holds waits for them, then saves with both', async () => {
  // Typed on a shared line the server has not written: the file lacks it.
  keepEarlierTyping('one\ntwo\nshared\nmine\n', { baseline: 'one\ntwo\nshared\n', revision: 'r-shared' })
  server.files['notes.txt'].held = { type: 'held', message: 'Not enough room.' }
  const finder = openFinder(fileSource({ liveSync: true }))
  const saveNow = async () => {
    finder.editor()?.props.onSave()
    finder.button('Done')?.props.onClick()
    await new Promise(resolve => setTimeout(resolve, 1_100))
    await settle()
  }
  try {
    await settle()
    // Done at once, before any co-editing connection could answer.
    assert.equal(finder.editor()?.props.value, 'one\ntwo\nshared\nmine\n')
    await saveNow()
    assert.deepEqual(server.writes, [])
    // Combining now would take the shared line's absence as its removal.
    assert.match(finder.text(), /still being saved/)
    assert.equal(finder.button('Combine'), undefined)

    // Written: the file is now the very version the draft was typed on.
    server.files['notes.txt'] = { content: 'one\ntwo\nshared\n', revision: 'r-shared', held: null }
    projectChange({ path: 'notes.txt' })
    await settle()
    finder.button('Save here').props.onClick()
    await settle()
    await saveNow()
    assert.deepEqual(server.writes.map(({ path, content, expected }) => [path, content, expected]), [
      ['notes.txt', 'one\ntwo\nshared\nmine\n', 'r-shared'],
    ])
  } finally { finder.view.unmount() }
})
