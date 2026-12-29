/* Typing a co-editing session holds (the server would not write it, for
   room) keeps this editor's typing on top unsaved until the session says it
   is in the file. That can happen with no change left to hear of: recovery
   writes the file, a read then still says held, and the checkpoint settles
   after. The editor reads a held file again at every check for changes, so
   it sees the hold end and saves its typing. Drives the real ProjectFinder
   hooks. (A plain text file: a Markdown preview needs a DOM.) */
import test, { after, afterEach, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { QUERY_SHIM, HOOK_SHIM, elementsOf, flush, shimHooksFor } from './componentHooksHarness.mjs'

const hooks = shimHooksFor({
  '/components/Projects/ProjectFinder.jsx?hooks': {
    './ProjectSearch.jsx': 'export function useProjectFileIndex() { return { data: null, isError: false } }',
    './DiffLayout.jsx': 'export function useDiffLayout() { return ["split", []] }',
    '../../hooks/useHistoryDismiss.jsx': 'export function useHistoryDismiss() { return { open() {}, close() {} } }',
  },
  '/components/Projects/ProjectPdfPreview.jsx': {},
})

const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx?hooks')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
after(() => vite.close())

// The page, with its waits (the change check's cadence, autosave) shortened.
let longestWait
const quick = (fn, ms) => setTimeout(fn, Math.min(ms, longestWait))
globalThis.window = Object.assign(new EventTarget(), { setTimeout: quick, clearTimeout, setInterval, clearInterval })
globalThis.document ??= { addEventListener() {}, removeEventListener() {}, hidden: false, visibilityState: 'visible' }

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const revisionOf = async text => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
  byte => byte.toString(16).padStart(2, '0'),
).join('')

// The project on its server: the file (missing when undefined, a picture
// when `PICTURE`), whether its session holds typing (each read of a text file
// says), the change pages the editor's checks get, and saves.
const PICTURE = Symbol('picture')
let server
function fileSource() {
  const own = server
  return {
    id: 'project-1',
    liveSync: true,
    documentUrl: 'wss://example.test/projects/project-1/document',
    changes: async cursor => (cursor === null
      ? json({ cursor: 0, changes: [] })
      : json(own.pages.shift() || { cursor, changes: [] })),
    filesKey: path => ['projects', 'files', 'project-1', path],
    gitStatusKey: () => ['projects', 'git', 'project-1', 'status'],
    gitDiffKey: path => ['projects', 'git', 'project-1', 'diff', path],
    files: async () => json({ entries: [] }),
    gitStatus: async () => json({ available: false }),
    gitDiff: async () => json({ available: false }),
    readFile: async path => {
      own.reads += 1
      // As the server does: whether it is held, then the file, both from
      // before the answer goes out.
      const { held, files: { [path]: content } } = own
      if (content === undefined) {
        await own.answer?.()
        return json({ detail: 'Not found' }, 404)
      }
      if (content === PICTURE) {
        await own.answer?.()
        return new Response(new Uint8Array([137, 80, 78, 71]), { headers: { 'content-type': 'image/png', etag: '"picture"' } })
      }
      const revision = await revisionOf(content)
      await own.answer?.()
      return json({ content, revision, held })
    },
    writeFile: async (path, content, expected) => {
      if (await revisionOf(own.files[path]) !== expected) return json({ detail: { code: 'file_revision_conflict' } }, 409)
      own.files[path] = content
      own.writes.push(content)
      return json({ ok: true, revision: await revisionOf(content) })
    },
    invalidate: async () => {},
    ...own.source,
  }
}

beforeEach(() => {
  longestWait = 20
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {}, key: () => null, length: 0 }
  server = { files: { 'notes.txt': 'one\n' }, held: null, pages: [], reads: 0, writes: [] }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
})

// A finder left mounted keeps checking for changes on the page's (shortened)
// timer, so this file's process would never exit: each test's finder is
// unmounted after it, however the test ended.
const mounted = new Set()
afterEach(() => {
  for (const view of mounted) view.unmount()
  mounted.clear()
})

function openFinder() {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: fileSource(), file: 'notes.txt', openFiles: ['notes.txt'], onOpenFile() {} }
  const view = renderHook(next => ProjectFinder(next), props)
  mounted.add(view)
  const all = () => elementsOf(view.result.current)
  return {
    view,
    editor: () => all().find(element => typeof element.props.onChange === 'function' && element.props.label === 'Edit notes.txt'),
    button: label => all().find(element => (element.type === 'button' || ['ToolbarButton', 'Button'].includes(element.type?.name)) && [element.props.children].flat().includes(label)),
  }
}

const settle = async () => { for (let turn = 0; turn < 8; turn += 1) await flush() }
async function until(reached, ms = 3000) {
  for (let waited = 0; waited < ms && !reached(); waited += 10) await new Promise(resolve => setTimeout(resolve, 10))
  return reached()
}

// Opens notes.txt for editing and returns its live session. The file read
// hashes on a worker thread, so it can take more than a few turns.
async function editNotes(finder) {
  assert.ok(await until(() => finder.button(' Edit')), 'the file opens')
  finder.button(' Edit').props.onClick()
  assert.ok(await until(() => finder.editor()), 'the editor opens')
  await settle()
  return finder.editor().props.live
}

test('typing held behind shared typing saves once the checkpoint settles, with no change left to hear of', async () => {
  const finder = openFinder()
  const live = await editNotes(finder)
  live.onUp('one\n')
  await settle()
  finder.editor().props.onChange('one\nshared\n')
  await settle()
  // The server will not write the shared typing (no room): the session
  // holds it, and this editor's typing on top waits.
  server.held = { type: 'held', code: 'storage_low', message: 'No room.' }
  live.onEnd({ reason: 'held', message: 'No room.', mounted: true, pending: true, text: 'one\nshared\nmine\n', base: 'one\nshared\n' })
  assert.ok(await until(() => finder.editor()?.props.value === 'one\nshared\nmine\n'), 'the typing on top stays in the editor')
  // Read again at every check while held; the file lacks the shared
  // typing yet, which must not read as removed from the editor.
  const readsHeld = server.reads
  assert.ok(await until(() => server.reads >= readsHeld + 3), 'a held file is read at every check')
  assert.equal(finder.editor().props.value, 'one\nshared\nmine\n')
  assert.deepEqual(server.writes, [], 'held: nothing of it is saved')
  // Recovery writes the shared typing; a read of that change still says
  // held, as the checkpoint is saved just after.
  server.files['notes.txt'] = 'one\nshared\n'
  server.held = { type: 'held', code: 'unwritten' }
  server.pages.push({ cursor: 1, changes: [{ path: 'notes.txt' }] })
  const readsBefore = server.reads
  assert.ok(await until(() => server.pages.length === 0 && server.reads > readsBefore), 'the change is read')
  await new Promise(resolve => setTimeout(resolve, 100))
  assert.deepEqual(server.writes, [], 'still held')
  assert.equal(finder.editor().props.value, 'one\nshared\nmine\n')
  // The checkpoint settles: no new revision, no change row.
  server.held = null
  assert.ok(await until(() => server.files['notes.txt'] === 'one\nshared\nmine\n'), 'the typing on top saves')
  assert.deepEqual(server.writes, ['one\nshared\nmine\n'])
})

// Every string the finder shows, for what a person can read.
const shown = finder => elementsOf(finder.view.result.current)
  .flatMap(element => [element.props.children].flat()).filter(child => typeof child === 'string').join(' ')

async function openHeld() {
  const finder = openFinder()
  const live = await editNotes(finder)
  live.onUp('one\n')
  await settle()
  server.held = { type: 'held', code: 'storage_low', message: 'No room.' }
  live.onEnd({ reason: 'held', message: 'No room.', mounted: true, pending: true, text: 'one\nshared\nmine\n', base: 'one\nshared\n' })
  await until(() => shown(finder).includes('saved'))
  await settle()
  return finder
}

test('the owner saves held typing herself, and what she typed on top follows', async () => {
  const asked = []
  let refuse = true
  server.source = {
    saveHeld: async path => {
      asked.push(path)
      if (refuse) return { held: { type: 'held', message: 'Still no room.' } }
      server.files[path] = 'one\nshared\n'
      server.held = null
      return { held: null }
    },
  }
  const finder = await openHeld()
  assert.ok(await until(() => finder.button('Save it now')), 'the owner is offered the save')
  assert.ok(!shown(finder).includes('No room.'), 'the message for collaborators is not shown to her')
  await finder.button('Save it now').props.onClick()
  assert.ok(await until(() => shown(finder).includes('Still no room.')), 'a save that did not land says so')
  assert.deepEqual(server.writes, [])
  refuse = false
  await finder.button('Save it now').props.onClick()
  assert.ok(await until(() => server.files['notes.txt'] === 'one\nshared\nmine\n'), 'her own typing saves on top')
  assert.ok(await until(() => !finder.button('Save it now')), 'nothing is held any more')
  assert.deepEqual(asked, ['notes.txt', 'notes.txt'])
})

test('a collaborator sees why the typing waits, and no save of their own', async () => {
  const finder = await openHeld()
  assert.ok(!finder.button('Save it now'))
  const text = shown(finder)
  assert.ok(text.includes('kept and saved once it can be'), text)
})

// The next read of the file leaves with what the server has then, and its
// answer waits for `release()`.
function stallNextRead() {
  let release
  let stalled = false
  const late = new Promise(resolve => { release = resolve })
  server.answer = () => {
    if (stalled) return null
    stalled = true
    return late
  }
  return { release: () => release(), stalled: () => stalled }
}

test('a read from before the hold ended, answering last, takes nothing back', async () => {
  server.source = {
    saveHeld: async path => {
      server.files[path] = 'one\nshared\n'
      server.held = null
      return { held: null }
    },
  }
  const finder = await openHeld()
  assert.ok(await until(() => finder.button('Save it now')))
  // The next check's read leaves with the file from before, and stalls.
  let answerLate
  let stalled = false
  const late = new Promise(resolve => { answerLate = resolve })
  server.answer = () => {
    if (stalled) return null
    stalled = true
    return late
  }
  assert.ok(await until(() => stalled), 'a check reads the held file')
  // The hold ends, and it answers before autosave gets to her typing.
  longestWait = 300
  finder.button('Save it now').props.onClick()
  assert.ok(await until(() => !finder.button('Save it now') && !finder.button('Saving…')), 'the hold ends')
  assert.deepEqual(server.writes, [])
  answerLate()
  assert.ok(await until(() => server.writes.length), 'her typing saves on top')
  assert.deepEqual(server.writes, ['one\nshared\nmine\n'])
  assert.equal(finder.editor().props.value, 'one\nshared\nmine\n')
  assert.ok(!finder.button('Load latest'), 'nothing to choose')
})

// Answers can arrive out of order. One that finds the file gone or no longer
// text, from a read that left while it was so and the hold still on, is from
// before that hold ended as much as a text answer is.
for (const [what, then] of [['gone', undefined], ['no longer text', PICTURE]]) {
  test(`a read from before the hold ended that found the file ${what}, answering last, takes nothing back`, async () => {
    server.source = {
      saveHeld: async path => {
        server.files[path] = 'one\nshared\n'
        server.held = null
        return { held: null }
      },
    }
    const finder = await openHeld()
    assert.ok(await until(() => finder.button('Save it now')))
    const before = server.files['notes.txt']
    server.files['notes.txt'] = then
    const read = stallNextRead()
    assert.ok(await until(() => read.stalled()), 'a check reads the held file')
    server.files['notes.txt'] = before
    longestWait = 300
    finder.button('Save it now').props.onClick()
    assert.ok(await until(() => server.writes.length), 'her typing saves on top')
    read.release()
    // Every moment after the late answer: still her text, in the editor, with nothing to choose.
    for (let look = 0; look < 40; look += 1) {
      await new Promise(resolve => setTimeout(resolve, 5))
      assert.equal(finder.editor()?.props.value, 'one\nshared\nmine\n', 'the editor stays on her saved text')
      assert.ok(!finder.button('Load latest') && !finder.button('Close file'), shown(finder))
    }
    assert.deepEqual(server.writes, ['one\nshared\nmine\n'])
  })
}

test('Load latest while typing is held shows the file as it is now, and the held typing stays the session\'s', async () => {
  server.source = {
    saveHeld: async path => {
      server.files[path] = `${server.files[path]}shared\n`
      server.held = null
      return { held: null }
    },
  }
  const finder = await openHeld()
  // Replaced elsewhere while held: her typing waits for a choice.
  server.files['notes.txt'] = PICTURE
  assert.ok(await until(() => finder.button('Load latest')), 'the choice is asked')
  server.files['notes.txt'] = 'other\n'
  finder.button('Load latest').props.onClick()
  assert.ok(await until(() => !finder.button('Load latest') && !finder.editor()), 'she gave up her typing for the file as it is now')
  assert.ok(shown(finder).includes('other\n'), shown(finder))
  assert.ok(finder.button('Save it now'), 'what the session holds is still offered, not given up with her typing')
  // The session's typing then lands; nothing of hers is saved over it.
  await finder.button('Save it now').props.onClick()
  assert.ok(await until(() => !finder.button('Save it now')), 'nothing is held any more')
  assert.ok(await until(() => shown(finder).includes('other\nshared\n')), 'the file shows the session\'s typing')
  await new Promise(resolve => setTimeout(resolve, 100))
  assert.deepEqual(server.writes, [], 'her given-up typing is not saved')
})
