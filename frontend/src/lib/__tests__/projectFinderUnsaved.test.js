/* Typing in a project file that has not saved: saved at once when its file or
   the project is left, asked about before the page closes, and copied to this
   browser. What an earlier visit left is offered (KeptTyping) and never put
   back into its file. Drives the real ProjectFinder hooks; the tests play the
   co-editing session as CodeEditor passes it on. (Plain text and CSV files: a
   Markdown preview needs a DOM.) */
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
  '/components/Projects/KeptTyping.jsx?hooks': {},
  '/components/Projects/ProjectPdfPreview.jsx': {},
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx?hooks')
const { default: KeptTyping } = await vite.ssrLoadModule('/src/components/Projects/KeptTyping.jsx?hooks')
const { leftTyping } = await vite.ssrLoadModule('/src/lib/typingCopies.js')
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
// The texts copied to this browser, whoever has them.
const copied = () => Array.from({ length: localStorage.length }, (_, index) => localStorage.key(index))
  .filter(key => key.startsWith('draft:project-typing:')).map(key => JSON.parse(localStorage.getItem(key)).text)
const offered = () => leftTyping('project-1').map(copy => copy.text)

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const revisionOf = async text => Buffer.from(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))).toString('hex')

// The project on its server. `down` refuses saves; `holds` keeps the next ones
// on their way; `images` are files an image took the place of.
let server
function fileSource(extra) {
  const own = server
  return {
    id: 'project-1',
    liveSync: true,
    documentUrl: 'wss://example.test/document',
    changes: async () => json({ cursor: 1, changes: [] }),
    filesKey: path => ['files', path],
    gitStatusKey: () => ['git'],
    gitDiffKey: path => ['diff', path],
    files: async () => json({ entries: [] }),
    gitStatus: async () => json({ available: false }),
    gitDiff: async () => json({ available: false }),
    readFile: async path => {
      if (own.images.has(path)) return new Response(new Blob(['x']), { headers: { 'content-type': 'image/png', etag: '"image"' } })
      if (own.files[path] === undefined) return json({ detail: 'Not found' }, 404)
      return json({ content: own.files[path], revision: await revisionOf(own.files[path]) })
    },
    writeFile: async (path, content, expected) => {
      own.writes.push({ path, content })
      await own.holds.shift()
      if (own.down) return json({ detail: 'That could not be saved.' }, 500)
      const now = own.images.has(path) ? 'image' : own.files[path] === undefined ? null : await revisionOf(own.files[path])
      if (now !== expected) return json({ detail: { code: 'file_revision_conflict', message: 'Changed' } }, 409)
      own.files[path] = content
      return json({ revision: await revisionOf(content) })
    },
    keepVersion: async () => json({}),
    invalidate: async () => {},
    ...extra,
  }
}

let opened
beforeEach(() => {
  globalThis.window = Object.assign(new EventTarget(), { setTimeout, clearTimeout, setInterval, clearInterval })
  globalThis.document = Object.assign(new EventTarget(), { hidden: false, visibilityState: 'visible' })
  globalThis.localStorage = memoryStorage()
  localStorage.setItem('token', 'owner-token')
  server = { files: { 'notes.txt': 'one\ntwo\n', 'other.txt': 'other\n', 'table.csv': 'a,b\n1,2\n3,4\n' }, images: new Set(), writes: [], down: false, holds: [] }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
  opened = []
})
afterEach(() => { for (const view of opened) view.unmount() })

function openFinder({ source, file = 'notes.txt', ...extra } = {}) {
  const props = { projectId: 'project-1', projectName: 'Notes', fileSource: source || fileSource(), file, openFiles: Object.keys(server.files), onOpenFile() {}, ...extra }
  const view = renderHook(next => ProjectFinder(next), props)
  opened.push(view)
  const all = () => elementsOf(view.result.current)
  return {
    show: (next, more) => view.rerender({ ...props, file: next, ...more }),
    leave: () => view.unmount(),
    editor: () => all().find(element => element.props.label?.startsWith?.('Edit ')),
    cell: label => all().find(element => element.type === 'input' && element.props['aria-label'] === label),
    kept: () => all().find(element => 'onKeep' in element.props),
    text: () => all().flatMap(element => [element.props.children].flat()).filter(child => typeof child === 'string').join('\n'),
    button: label => all().find(element => (element.type === 'button' || ['ToolbarButton', 'Button'].includes(element.type?.name)) && [element.props.children].flat().some(child => child === label || child?.trim?.() === label)),
  }
}
const settle = async () => { for (let turn = 0; turn < 8; turn += 1) await flush() }
async function until(reached) {
  for (let waited = 0; waited < 2000 && !reached(); waited += 10) await new Promise(resolve => setTimeout(resolve, 10))
  return reached()
}
function closingAsks() {
  const event = new Event('beforeunload', { cancelable: true })
  window.dispatchEvent(event)
  return event.defaultPrevented
}
async function edit(finder) {
  assert.ok(await until(() => finder.button(' Edit')))
  finder.button(' Edit').props.onClick()
  await settle()
}
async function typing(finder, text = 'one\ntwo\nmine\n') {
  await edit(finder)
  finder.editor().props.onChange(text)
  await settle()
}
// The file co-edited, with typing its session has not had confirmed.
async function coEditing(finder, { base = 'one\ntwo\n', text = 'one\ntwo\nmine\n' } = {}) {
  await edit(finder)
  const live = finder.editor().props.live
  live.onUp(base)
  await settle()
  finder.editor().props.onChange(text)
  live.onPending(true)
  await settle()
  let over = false
  const end = (how = {}) => {
    if (over) return
    over = true
    live.onEnd({ mounted: false, pending: true, reason: 'closed', base, text, ...how })
  }
  // Its editor closes; `end` is how the session then ends.
  return { live, end, close: () => live.onDetach({ pending: true, base, text, stop: () => end() }) }
}

for (const [name, leave] of Object.entries({
  'the project is left': finder => finder.leave(),
  'another file is shown': finder => finder.show('other.txt'),
})) {
  test(`${name}: typing saves at once, and results are told`, async () => {
    const told = []
    const finder = openFinder({ onSourceChanged: async (path, how) => { told.push([path, how.typing]) } })
    await typing(finder)
    leave(finder)
    assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n' && copied().length === 0))
    assert.equal(server.writes.length, 1)
    assert.ok(await until(() => told.length))
    assert.deepEqual(told, [['notes.txt', true]])
  })

  test(`${name} with co-edited typing not confirmed: it saves if the session cannot send it`, async () => {
    for (const how of ['confirmed', 'saved', 'refused']) {
      server.files['notes.txt'] = 'one\ntwo\n'
      server.writes = []
      const finder = openFinder()
      const session = await coEditing(finder)
      server.down = how === 'refused'
      leave(finder)
      session.close()
      await settle()
      assert.deepEqual(copied(), ['one\ntwo\nmine\n'], 'copied while the session still sends it')
      assert.deepEqual(offered(), [], 'and not offered')
      assert.deepEqual(server.writes, [], 'nor sent a second way')
      session.end(how === 'confirmed' ? { pending: false, base: 'one\ntwo\nmine\n' } : {})
      if (how === 'refused') {
        assert.ok(await until(() => server.writes.length === 1))
        finder.leave()
        assert.ok(await until(() => offered().includes('one\ntwo\nmine\n')))
      } else {
        assert.ok(await until(() => copied().length === 0))
        assert.equal(server.writes.length, how === 'saved' ? 1 : 0)
        finder.leave()
      }
    }
  })
}

test('a save that fails as the project is left is offered on return, never put back into the file', async () => {
  const first = openFinder()
  await typing(first)
  server.down = true
  first.leave()
  assert.ok(await until(() => offered().length))
  server.down = false
  server.files['notes.txt'] = 'one\ntwo\ntheirs\n'
  const again = openFinder()
  assert.ok(await until(() => again.kept()))
  await edit(again)
  assert.equal(again.editor().props.value, 'one\ntwo\ntheirs\n')
  const [copy] = leftTyping('project-1')
  await again.kept().props.onKeep(copy)
  assert.deepEqual(copied(), [])
  assert.equal(server.files['notes.txt'], 'one\ntwo\ntheirs\n')
  const made = Object.keys(server.files).find(path => /^notes-draft-\d+\.txt$/.test(path))
  assert.equal(server.files[made], 'one\ntwo\nmine\n')
})

test('closing the page asks while typing is not saved, and leaves it copied', async () => {
  const finder = openFinder()
  await edit(finder)
  assert.equal(closingAsks(), false)
  finder.editor().props.onChange('one\ntwo\nmine\n')
  await settle()
  assert.equal(closingAsks(), true)
  server.down = true
  window.dispatchEvent(new Event('pagehide'))
  assert.deepEqual(copied(), ['one\ntwo\nmine\n'])
  assert.equal(server.writes.length, 1, 'the save starts at once too')
  await settle()
  finder.editor().props.onChange('one\ntwo\n')
  await settle()
  assert.equal(closingAsks(), false, 'typed back: nothing to lose')
  assert.deepEqual(copied(), [])
})

test('co-edited typing is asked about and copied until the session confirms it', async () => {
  const finder = openFinder()
  const { live } = await coEditing(finder)
  assert.equal(closingAsks(), true)
  window.dispatchEvent(new Event('pagehide'))
  assert.deepEqual(copied(), ['one\ntwo\nmine\n'])
  assert.deepEqual(server.writes, [], 'the session sends it')
  live.onPending(false)
  await settle()
  assert.equal(closingAsks(), false)
  assert.deepEqual(copied(), [])
})

test('a save landing drops the copy of exactly its text, not of newer typing', async () => {
  const finder = openFinder()
  let land
  server.holds.push(new Promise(resolve => { land = resolve }))
  await typing(finder)
  finder.editor().props.onSave()
  assert.ok(await until(() => server.writes.length === 1))
  finder.editor().props.onChange('one\ntwo\nmine\nmore\n')
  window.dispatchEvent(new Event('pagehide'))
  land()
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nmine\n'))
  await settle()
  assert.deepEqual(copied(), ['one\ntwo\nmine\nmore\n'])
})

test('an older save still on its way never lands over the typing saved as the project was left', async () => {
  const finder = openFinder()
  let land
  server.holds.push(new Promise(resolve => { land = resolve }))
  await typing(finder, 'one\ntwo\nold\n')
  finder.editor().props.onSave()
  assert.ok(await until(() => server.writes.length === 1))
  finder.editor().props.onChange('one\ntwo\nnewest\n')
  await settle()
  finder.leave()
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nnewest\n'))
  land()
  await new Promise(resolve => setTimeout(resolve, 100))
  assert.equal(server.files['notes.txt'], 'one\ntwo\nnewest\n')
  assert.deepEqual(copied(), [])
})

test('the same for a file left for another, shown again and typed in on the same line', async () => {
  const finder = openFinder()
  let land
  server.holds.push(new Promise(resolve => { land = resolve }))
  await typing(finder, 'one\ntwo\nold\n')
  finder.show('other.txt')
  assert.ok(await until(() => server.writes.length === 1))
  finder.show('notes.txt')
  assert.ok(await until(() => finder.editor()?.props.value === 'one\ntwo\nold\n'))
  finder.editor().props.onChange('one\ntwo\nnewest\n')
  await settle()
  finder.leave()
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nnewest\n'))
  land()
  await new Promise(resolve => setTimeout(resolve, 100))
  assert.equal(server.files['notes.txt'], 'one\ntwo\nnewest\n')
  assert.deepEqual(copied(), [])
})

test('an older save that gets no answer after newer typing was saved leaves nothing unsaved', async () => {
  const finder = openFinder()
  let lose
  server.holds.push(new Promise((_, reject) => { lose = () => reject(new TypeError('Failed to fetch')) }))
  await typing(finder, 'one\ntwo\nold\n')
  finder.show('other.txt')
  assert.ok(await until(() => server.writes.length === 1))
  finder.show('notes.txt')
  assert.ok(await until(() => finder.editor()?.props.value === 'one\ntwo\nold\n'))
  finder.editor().props.onChange('one\ntwo\nnewest\n')
  await settle()
  finder.editor().props.onSave()
  assert.ok(await until(() => server.files['notes.txt'] === 'one\ntwo\nnewest\n'))
  await until(() => !closingAsks())
  lose()
  await settle()
  finder.editor().props.onChange('one\ntwo\nnewest\nmore\n')
  await settle()
  finder.editor().props.onChange('one\ntwo\nnewest\n')
  await settle()
  assert.equal(closingAsks(), false)
  assert.deepEqual(copied(), [])
  assert.equal(server.files['notes.txt'], 'one\ntwo\nnewest\n')
})

test('typing in the sheet while the session still sends what was typed in the code keeps both, and someone else’s row', async () => {
  const finder = openFinder({ file: 'table.csv' })
  const base = 'a,b\n1,2\n3,4\n'
  await edit(finder)
  finder.button('Code').props.onClick()
  await settle()
  const live = finder.editor().props.live
  live.onUp(base)
  finder.editor().props.onChange('a,b\n1,code\n3,4\n')
  live.onPending(true)
  await settle()
  finder.button('Preview').props.onClick()
  await settle()
  let end = () => { end = () => {}; live.onEnd({ mounted: false, pending: true, reason: 'closed', base, text: 'a,b\n1,code\n3,4\n' }) }
  live.onDetach({ pending: true, base, text: 'a,b\n1,code\n3,4\n', stop: () => end() })
  await settle()
  server.files['table.csv'] = `${base}5,6\n`
  finder.cell('Row 2, column 2').props.onChange({ target: { value: 'sheet' } })
  await settle()
  end()
  await settle()
  assert.equal(finder.cell('Row 2, column 2').props.value, 'sheet')
  assert.equal(finder.cell('Row 1, column 2').props.value, 'code')
  assert.ok(await until(() => server.files['table.csv'] === 'a,b\n1,code\n3,sheet\n5,6\n'))
  finder.leave()
  assert.ok(await until(() => copied().length === 0))
})

for (const coEdited of [false, true]) {
  test(`an image taking the file's place keeps ${coEdited ? 'co-edited typing not confirmed' : 'typing not saved'}, to keep as a new file`, async () => {
    const finder = openFinder()
    if (coEdited) await coEditing(finder)
    else await typing(finder)
    server.images.add('notes.txt')
    window.dispatchEvent(Object.assign(new Event('mobius:project-change'), { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
    assert.ok(await until(() => finder.button('Load latest')))
    assert.match(finder.text(), /replaced elsewhere/)
    assert.equal(finder.editor().props.value, 'one\ntwo\nmine\n')
    finder.button('Keep as a new file').props.onClick()
    assert.ok(await until(() => Object.entries(server.files).some(([path, text]) => /-draft-/.test(path) && text === 'one\ntwo\nmine\n')))
    assert.deepEqual(copied(), [])
  })
}

// The original is gone, or the same line changed there too (an app's source,
// whose server leaves that choice to the editor).
for (const gone of [true, false]) {
  test(`typing on while “Keep as a new file” is at work goes on in the new file (${gone ? 'the original is gone' : 'changed elsewhere'})`, async () => {
    let finder
    let open = Object.keys(server.files)
    const source = fileSource(gone ? {} : { keepVersion: undefined })
    const show = path => { finder.show(path, { ...workspace, openFiles: open }) }
    const workspace = {
      fileSource: source,
      onOpenFile: path => { open = [...new Set([...open, path])]; show(path) },
      onFilesRemoved: path => { open = open.filter(tab => tab !== path); finder.show(open.at(-1), { ...workspace, openFiles: open }) },
    }
    finder = openFinder({ source, ...workspace })
    await typing(finder, 'one\nmine\n')
    if (gone) delete server.files['notes.txt']
    else server.files['notes.txt'] = 'one\ntheirs\n'
    window.dispatchEvent(Object.assign(new Event('mobius:project-change'), { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
    assert.ok(await until(() => finder.button('Keep as a new file')))
    let written
    let refreshed
    server.holds.push(new Promise(resolve => { written = resolve }))
    source.invalidate = () => new Promise(resolve => { refreshed = resolve })
    finder.button('Keep as a new file').props.onClick()
    assert.ok(await until(() => server.writes.length === 1))
    finder.editor().props.onChange('one\nmine\nduring\n')
    await settle()
    written()
    assert.ok(await until(() => refreshed))
    const made = server.writes[0].path
    assert.match(made, /^notes-draft-\d+\.txt$/)
    assert.equal(finder.editor().props.value, 'one\nmine\nduring\n')
    assert.equal(finder.editor().props.label, `Edit ${made}`)
    finder.editor().props.onChange('one\nmine\nduring\nafter\n')
    await settle()
    window.dispatchEvent(new Event('pagehide'))
    assert.deepEqual(copied(), ['one\nmine\nduring\nafter\n'], 'copied once, for the new file')
    refreshed()
    assert.ok(await until(() => server.files[made] === 'one\nmine\nduring\nafter\n'))
    assert.ok(await until(() => copied().length === 0))
    assert.equal(server.files['notes.txt'], gone ? undefined : 'one\ntheirs\n')
    assert.equal(open.includes('notes.txt'), !gone)
  })
}

test('typing on while “Keep as a new file” is at work stays copied when the browser has no room for another copy', async () => {
  let finder
  const source = fileSource()
  const show = path => finder.show(path, { ...workspace, openFiles: [path] })
  const workspace = { fileSource: source, onOpenFile: show, onFilesRemoved() {} }
  finder = openFinder({ source, ...workspace })
  await typing(finder)
  delete server.files['notes.txt']
  window.dispatchEvent(Object.assign(new Event('mobius:project-change'), { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
  assert.ok(await until(() => finder.button('Keep as a new file')))
  let written
  server.holds.push(new Promise(resolve => { written = resolve }))
  finder.button('Keep as a new file').props.onClick()
  assert.ok(await until(() => server.writes.length === 1))
  finder.editor().props.onChange('one\ntwo\nmine\nduring\n')
  await settle()
  window.dispatchEvent(new Event('pagehide'))
  localStorage.setItem = () => { throw new Error('QuotaExceededError') }
  written()
  const made = server.writes[0].path
  assert.ok(await until(() => finder.editor()?.props.label === `Edit ${made}`))
  assert.equal(finder.editor().props.value, 'one\ntwo\nmine\nduring\n')
  server.down = true
  assert.ok(await until(() => server.writes.length === 2))
  await settle()
  assert.deepEqual(copied(), ['one\ntwo\nmine\nduring\n'], 'the save was refused')
  server.down = false
  finder.editor().props.onSave()
  assert.ok(await until(() => server.files[made] === 'one\ntwo\nmine\nduring\n'))
  assert.ok(await until(() => copied().length === 0))
})

test('a project left while “Keep as a new file” is at work offers what was typed since', async () => {
  const finder = openFinder()
  const session = await coEditing(finder)
  delete server.files['notes.txt']
  window.dispatchEvent(Object.assign(new Event('mobius:project-change'), { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
  assert.ok(await until(() => finder.button('Keep as a new file')))
  let written
  server.holds.push(new Promise(resolve => { written = resolve }))
  finder.button('Keep as a new file').props.onClick()
  assert.ok(await until(() => server.writes.length === 1))
  const text = 'one\ntwo\nmine\nduring\n'
  finder.editor().props.onChange(text)
  await settle()
  finder.leave()
  session.live.onDetach({ pending: true, base: 'one\ntwo\n', text, stop: () => session.end({ text }) })
  written()
  assert.ok(await until(() => Object.values(server.files).includes('one\ntwo\nmine\n')))
  await settle()
  session.end({ text })
  assert.ok(await until(() => offered().includes(text)))
})

test('what is asked about one file is not asked about the next while it loads', async () => {
  const source = fileSource()
  const read = source.readFile
  source.readFile = (path, options) => (path === 'other.txt' ? new Promise(() => {}) : read(path, options))
  const finder = openFinder({ source })
  await typing(finder)
  delete server.files['notes.txt']
  window.dispatchEvent(Object.assign(new Event('mobius:project-change'), { detail: { projectId: 'project-1', change: { path: 'notes.txt' } } }))
  assert.ok(await until(() => finder.button('Keep as a new file')))
  finder.show('other.txt', { fileSource: source })
  await settle()
  assert.equal(finder.button('Keep as a new file'), undefined)
})

test('a tab closed without saving lets its typing go: neither saved nor offered', async () => {
  const discardTypingRef = { current: null }
  const finder = openFinder({ discardTypingRef })
  server.down = true
  await typing(finder)
  finder.editor().props.onSave()
  assert.ok(await until(() => server.writes.length === 1))
  await settle()
  server.down = false
  discardTypingRef.current('notes.txt')
  finder.show('other.txt', { openFiles: ['other.txt'] })
  await settle()
  finder.leave()
  await settle()
  assert.equal(server.files['notes.txt'], 'one\ntwo\n')
  assert.deepEqual(copied(), [])
})

test('a file still loading is not edited: the text shown is still the last file’s', async () => {
  let load
  const source = fileSource()
  const read = source.readFile
  source.readFile = async (path, options) => { if (path === 'other.txt') await new Promise(resolve => { load = resolve }); return read(path, options) }
  const finder = openFinder({ source })
  assert.ok(await until(() => finder.button(' Edit')))
  finder.show('other.txt', { fileSource: source })
  await settle()
  finder.show('other.txt', { fileSource: source })
  assert.equal(finder.button(' Edit'), undefined)
  load()
  assert.ok(await until(() => finder.button(' Edit')))
})

// KeptTyping itself, over copies of an earlier visit.
function leave(path, text, at = Date.now() - 60_000) {
  localStorage.setItem(`draft:project-typing:${path}`, JSON.stringify({ scope: 'project-1', path, text, at }))
}
function card(props) {
  const source = fileSource()
  const view = renderHook(() => KeptTyping({ source, busy: false, onKeep: async () => {}, ...props }))
  opened.push(view)
  const all = () => elementsOf(view.result.current)
  return { all, button: label => all().find(element => (element.type === 'button' || element.type?.name === 'Button') && element.props.children === label) }
}

test('Copy on left text says so only when the text was copied', async () => {
  leave('notes.txt', 'one\ntwo\nmine\n')
  const { all, button } = card()
  assert.ok(await until(() => button('Copy')))
  const alert = () => all().find(element => element.props.role === 'alert')?.props.children
  // Nothing in Node can copy.
  button('Copy').props.onClick()
  assert.ok(await until(() => /Couldn’t copy/.test(alert())))
  assert.ok(button('Copy'), 'the button does not claim it')
  const written = []
  const clipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async text => { written.push(text) } } })
  try {
    button('Copy').props.onClick()
    assert.ok(await until(() => button('Copied')))
    assert.deepEqual(written, ['one\ntwo\nmine\n'])
    assert.equal(alert(), undefined)
  } finally {
    if (clipboard) Object.defineProperty(navigator, 'clipboard', clipboard)
    else delete navigator.clipboard
  }
})

test('text an earlier visit left is offered, except what its file already holds', async () => {
  leave('notes.txt', 'one\ntwo\nmine\n')
  leave('other.txt', 'other\n')
  const { all, button } = card()
  assert.ok(await until(() => all().length))
  assert.deepEqual(all().filter(element => element.type === 'pre').map(element => element.props.children), ['one\ntwo\nmine\n'])
  assert.deepEqual(copied(), ['one\ntwo\nmine\n'], 'the saved one is forgotten')
  assert.ok(button('Copy') && button('Keep as a new file'))
  button('Discard').props.onClick()
  assert.ok(await until(() => all().length === 0))
  assert.deepEqual(copied(), [])
  assert.deepEqual(server.writes, [])
})

test('someone who can only view is not offered a new file', async () => {
  leave('notes.txt', 'mine\n')
  const { all, button } = card({ onKeep: null })
  assert.ok(await until(() => all().length))
  assert.ok(button('Copy') && button('Discard'))
  assert.equal(button('Keep as a new file'), undefined)
})
