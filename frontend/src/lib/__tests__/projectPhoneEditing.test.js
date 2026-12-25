// Editing a project's files on a phone: long lines wrap in the editor, saved
// changes read inline, the file header names the file once, and Move… picks a
// folder instead of quietly creating one from a typo or a stale suggestion
// (CodeEditor, ProjectFinder, ProjectFileTree).
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { HOOK_SHIM, elementsOf, flush, shimHooksFor } from './componentHooksHarness.mjs'
import { foldersOfFiles, moveChoices, typedFolder } from '../projectFinderNav.js'

// The editor and its co-editing session, as each test makes them behave.
const editorStubs = {
  './codeEditorSetup.js': 'export const createCodeEditor = options => globalThis.__codeEditor.create(options)',
  '../../lib/liveDocument.js': 'export const openLiveDocument = options => globalThis.__codeEditor.live(options)',
}
const hooks = shimHooksFor({
  '/components/Projects/ProjectFileTree.jsx?hooks': {
    // The folder list comes from the project's file index; the test sets it.
    './ProjectSearch.jsx': 'export const useProjectFileIndex = () => globalThis.__projectFileIndex',
    // Möbius's own confirmation, answered by the test.
    '../../lib/confirmDialog.js': 'export const confirmDialog = async question => { globalThis.__confirmations.push(question); return globalThis.__confirmAnswer }',
  },
  '/components/Projects/CodeEditor.jsx?hooks': editorStubs,
  '/components/Projects/CodeEditor.jsx?hooks&stalled': editorStubs,
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: CodeEditor, wrapsLines } = await vite.ssrLoadModule('/src/components/Projects/CodeEditor.jsx')
// Whether the editor's code has loaded is page-wide state, so each test that
// depends on it loads its own copy of the module.
const freshCodeEditor = name => vite.ssrLoadModule(`/src/components/Projects/CodeEditor.jsx?${name}`)
const { default: HookedCodeEditor, loadCodeEditor: loadHookedEditor } = await vite.ssrLoadModule('/src/components/Projects/CodeEditor.jsx?hooks')
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx')
const { diffLayoutFor } = await vite.ssrLoadModule('/src/components/Projects/DiffLayout.jsx')
const { ProjectMoveRow } = await vite.ssrLoadModule('/src/components/Projects/ProjectFileTree.jsx?hooks')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { withRefs } = await import('./componentHooksHarness.mjs')
after(() => vite.close())
afterEach(() => {
  delete globalThis.__projectFileIndex
  delete globalThis.__confirmations
  delete globalThis.__codeEditor
  delete globalThis.__confirmAnswer
})

// ── The editor wraps prose everywhere, and code on a phone ──────────────────

test('prose wraps everywhere; code wraps only in a narrow editor', () => {
  for (const ext of ['md', 'markdown', 'txt', 'tex']) {
    assert.equal(wrapsLines(ext, false), true, ext)
    assert.equal(wrapsLines(ext, true), true, ext)
  }
  for (const ext of ['js', 'py', 'html', 'json']) {
    assert.equal(wrapsLines(ext, false), false, `${ext} keeps its lines on desktop`)
    assert.equal(wrapsLines(ext, true), true, `${ext} wraps on a phone`)
  }
})

test('until the editor loads, the file it shows wraps the same way', async () => {
  const { default: Editor } = await freshCodeEditor('wrap')
  const box = props => renderToStaticMarkup(React.createElement(Editor, { value: 'x', label: 'Edit', ...props }))
  assert.match(box({ ext: 'md' }), /<pre class="project-code-editor__reading project-code-editor__reading--wrap"/)
  assert.match(box({ ext: 'js' }), /<pre class="project-code-editor__reading">/)
  assert.match(box({ ext: 'js', narrow: true }), /project-code-editor__reading--wrap/)
})

test('while its code loads the editor shows the file as text nobody can type in; once loaded, Edit shows the editor with no stand-in', async () => {
  const { default: Editor, loadCodeEditor } = await freshCodeEditor('loading')
  const box = () => renderToStaticMarkup(React.createElement(Editor, { value: 'original', label: 'Edit notes', ext: 'txt' }))
  // Nothing typed or focused there can be lost when the editor takes its place.
  assert.match(box(), /<pre class="project-code-editor__reading[^"]*">original<\/pre>/)
  assert.doesNotMatch(box(), /<textarea|tabindex|contenteditable/i)
  assert.match(box(), /role="status"[^>]*>Opening the editor…</)
  assert.doesNotMatch(box(), /saved/i)
  await loadCodeEditor()
  assert.doesNotMatch(box(), /<textarea|<pre/)
  assert.doesNotMatch(box(), /Opening the editor/)
  assert.match(box(), /class="project-code-editor__host"(?! hidden)/)
})

// The editor as React commits it: effects run, and every state update renders again.
async function mountEditor(props) {
  const view = renderHook(() => withRefs(HookedCodeEditor({ value: 'original\n', label: 'Edit notes', ext: 'txt', ...props })))
  // Its code loads through Vite, which can take more than a turn.
  await loadHookedEditor().catch(() => {})
  await flush()
  return view
}
const fakeEditor = () => ({
  liveHost: {}, lineBreak: () => 'lf', destroy() {}, setDoc() {}, setLanguage: async () => {}, setWrap() {},
})

test('someone who will not wait for the editor gets a plain box that stays when the editor arrives', async () => {
  // An editor that would start: only the choice made keeps it away.
  let editors = 0
  globalThis.__codeEditor = { create: () => { editors += 1; return fakeEditor() } }
  const { default: Editor, loadCodeEditor } = await freshCodeEditor('hooks&stalled')
  const view = renderHook(() => withRefs(Editor({ value: 'original\n', label: 'Edit notes', ext: 'txt' })))
  const find = type => elementsOf(view.result.current).find(element => element.type === type)
  assert.equal(find('textarea'), undefined)
  find('button').props.onClick()
  assert.equal(find('textarea').props.autoFocus, true)
  await loadCodeEditor()
  await flush()
  assert.ok(find('textarea'), 'still the plain box')
  assert.equal(find('pre'), undefined)
  assert.equal(editors, 0)
  view.unmount()
})

test('an editor that cannot start leaves the plain box to edit the file', async () => {
  globalThis.__codeEditor = { create: () => { throw new Error('no editor') }, live: () => assert.fail('no session without an editor') }
  const typed = []
  const view = await mountEditor({ onChange: text => typed.push(text) })
  const box = elementsOf(view.result.current).find(element => element.type === 'textarea')
  assert.ok(box, 'the plain box')
  assert.equal(box.props.readOnly, false)
  assert.equal(elementsOf(view.result.current).some(element => element.type === 'pre' || element.props.role === 'status'), false)
  box.props.onChange({ target: { value: 'typed' } })
  assert.deepEqual(typed, ['typed'])
  view.unmount()
})

test('a co-editing session that cannot start leaves the editor saving the ordinary way, as when co-editing is not offered', async () => {
  const ended = []
  globalThis.__codeEditor = { create: fakeEditor, live: () => { throw new Error('no session') } }
  const view = await mountEditor({ live: { url: 'ws://x', path: 'notes.txt', opened: 'original\n', onEnd: handoff => ended.push(handoff) } })
  assert.deepEqual(ended, [{ reason: 'unavailable', pending: false, base: 'original\n', text: 'original\n', mounted: true }])
  const host = elementsOf(view.result.current).find(element => element.props.className === 'project-code-editor__host')
  assert.equal(host.props.hidden, false)
  assert.equal(elementsOf(view.result.current).some(element => element.type === 'textarea'), false)
  view.unmount()
})

// ── Saved changes read inline on a phone ────────────────────────────────────

test('a narrow Finder reads saved changes inline until the person picks a layout', () => {
  assert.equal(diffLayoutFor({ chosen: null, remembered: 'split', narrow: true }), 'unified')
  assert.equal(diffLayoutFor({ chosen: null, remembered: 'split', narrow: false }), 'split')
  assert.equal(diffLayoutFor({ chosen: null, remembered: 'unified', narrow: false }), 'unified')
  // The Side by side / Inline toggle still decides, at any width.
  assert.equal(diffLayoutFor({ chosen: 'split', remembered: 'unified', narrow: true }), 'split')
  assert.equal(diffLayoutFor({ chosen: 'unified', remembered: 'split', narrow: false }), 'unified')
})

// ── The tab names the file; its bar adds only the folder ───────────────────

function renderOpenFile(file) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const fail = async () => { throw new Error('no network in this test') }
  const fileSource = {
    id: 'project-1',
    readOnly: false,
    filesKey: path => ['projects', 'files', 'project-1', path],
    gitStatusKey: () => ['projects', 'git', 'project-1', 'status'],
    gitDiffKey: path => ['projects', 'git', 'project-1', 'diff', path],
    files: fail, gitStatus: fail, gitDiff: fail, readFile: fail,
  }
  client.setQueryData(fileSource.filesKey(''), { entries: [] })
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectFinder, { projectId: 'project-1', projectName: 'Garden', fileSource, file, onOpenFile() {}, openFiles: [file] })))
}

test('the file’s bar shows its folder only for a file inside one', () => {
  assert.doesNotMatch(renderOpenFile('notes.md'), /project-toolbar__path/)
  assert.match(renderOpenFile('docs/notes.md'), /class="project-toolbar__path" title="docs\/notes\.md">docs<\/span>/)
})

// ── Move… picks a folder ────────────────────────────────────────────────────

const FILES = [
  { path: 'notes.md' },
  { path: 'docs/guides/setup.md' },
  { path: 'docs/intro.md' },
  { path: 'data/raw/a.csv' },
]

test('the folders Move… offers are every folder holding a file, minus where the item is', () => {
  const folders = foldersOfFiles(FILES)
  assert.deepEqual(folders, ['data', 'data/raw', 'docs', 'docs/guides'])
  const note = { name: 'intro.md', path: 'docs/intro.md', type: 'file' }
  assert.deepEqual(moveChoices(folders, note, ''), ['', 'data', 'data/raw', 'docs/guides'])
  assert.deepEqual(moveChoices(folders, note, 'GUI'), ['docs/guides'])
  // A folder never moves into itself or anything inside it.
  const docs = { name: 'docs', path: 'docs', type: 'directory' }
  assert.deepEqual(moveChoices(folders, docs, ''), ['data', 'data/raw'])
  assert.equal(typedFolder(' /docs/guides/ '), 'docs/guides')
  assert.equal(typedFolder('/'), '')
})

test('a folder typed in full is offered first, so the list limit never hides it', () => {
  const folders = foldersOfFiles([
    ...Array.from({ length: 8 }, (_, number) => ({ path: `archive${number}/docs/a.md` })),
    { path: 'docs/b.md' },
  ])
  const note = { name: 'notes.md', path: 'notes.md', type: 'file' }
  const offered = moveChoices(folders, note, 'docs')
  assert.equal(offered.length, 8)
  assert.equal(offered[0], 'docs')
  assert.equal(moveChoices(folders, note, 'DOCS/')[0], 'docs')
})

// `existing` is what the server holds now; the list (`index`) may be older,
// partial, or not loaded. A move that may not create folders is refused for a
// folder the server does not have, as POST /move with create_parents: false,
// naming the item it was to move (`item`). `swapped` stands for another item
// put at the path while the question was open: the server refuses the
// confirmation and nothing moves.
function openMove({ entry, answer = false, index = { data: { files: FILES, truncated: false } }, existing = foldersOfFiles(FILES), item = 'item-1', swapped = false }) {
  let refetched = 0
  globalThis.__projectFileIndex = { isLoading: false, isError: false, ...index, refetch: async () => { refetched += 1 } }
  globalThis.__confirmations = []
  globalThis.__confirmAnswer = answer
  const moves = []
  const sent = []
  let done = 0
  const onMove = async (moved, folder, { createFolders, expectSource }) => {
    sent.push(expectSource)
    if (folder && !createFolders && !existing.includes(folder)) return { folderMissing: true, source: item }
    if (expectSource !== undefined && (swapped || expectSource !== item)) return false
    moves.push([moved.path, folder]); return true
  }
  const tree = { source: {}, busy: false, onMove }
  const view = renderHook(() => ProjectMoveRow({ entry, depth: 0, tree, onDone: () => { done += 1 } }))
  const elements = () => elementsOf(view.result.current)
  const field = () => elements().find(element => element.props.onSubmit)
  return {
    moves,
    sent,
    get done() { return done },
    get refetched() { return refetched },
    notes: () => elements().filter(element => element.type === 'p').map(note => note.props.children),
    wraps: () => elements().filter(element => element.type === 'button').every(button => button.props.className.includes('project-tree__main--path')),
    choices: () => elements().filter(element => element.type === 'button').map(button => elementsOf(button.props.children).find(child => child.props.className === 'project-tree__name').props.children),
    pick: label => elements().filter(element => element.type === 'button')
      .find(button => elementsOf(button.props.children).some(child => child.props.children === label)).props.onClick(),
    type: value => field().props.onChange(value),
    escapeFromChoices: () => elements().find(element => element.props.role === 'group').props.onKeyDown({ key: 'Escape', stopPropagation() {} }),
    enter: async () => { await field().props.onSubmit({ preventDefault() {} }); await flush() },
  }
}

// The confirmation names the destination once, in its message, so a long
// path is not repeated above where it can be read.
function namesFolderOnce(question, folder) {
  const text = `${question.title}\n${question.message}`
  assert.equal(text.split(`“${folder}”`).length - 1, 1, text)
  assert.ok(!question.title.includes(folder), question.title)
}

test('Move… lists the folders to tap, and tapping one moves the file there', async () => {
  const move = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' } })
  // Already at the top level, so that is not offered.
  assert.deepEqual(move.choices(), ['data', 'data/raw', 'docs', 'docs/guides'])
  move.type('guid')
  assert.deepEqual(move.choices(), ['docs/guides'])
  move.pick('docs/guides')
  await flush()
  assert.deepEqual(move.moves, [['notes.md', 'docs/guides']])
  assert.equal(move.done, 1)
})

test('Enter on an existing folder moves without asking', async () => {
  const move = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' } })
  move.type('docs/guides/')
  await move.enter()
  assert.deepEqual(globalThis.__confirmations, [])
  assert.deepEqual(move.moves, [['notes.md', 'docs/guides']])
})

test('a typed folder that does not exist is confirmed, and Cancel moves nothing', async () => {
  const move = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, answer: false })
  move.type('docs/gudies')
  await move.enter()
  assert.equal(globalThis.__confirmations.length, 1)
  namesFolderOnce(globalThis.__confirmations[0], 'docs/gudies')
  assert.deepEqual(move.moves, [])
  assert.equal(move.done, 0)

  const sure = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, answer: true })
  sure.type('docs/gudies')
  await sure.enter()
  assert.deepEqual(sure.moves, [['notes.md', 'docs/gudies']])
})

test('confirming moves only the item the question was about', async () => {
  const sure = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, answer: true })
  sure.type('docs/gudies')
  await sure.enter()
  assert.deepEqual(sure.sent, [undefined, 'item-1'], 'the confirmation names the item the server asked about')
  assert.equal(sure.done, 1)

  // Another item took the path while the question was open: the server
  // refuses, nothing moves, no second question, and the row stays to retry.
  const swapped = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, answer: true, swapped: true })
  swapped.type('docs/gudies')
  await swapped.enter()
  assert.deepEqual(swapped.sent, [undefined, 'item-1'])
  assert.equal(globalThis.__confirmations.length, 1)
  assert.deepEqual(swapped.moves, [])
  assert.equal(swapped.done, 0)
})

test('a long new destination is named once in the question, and still needs the confirmation', async () => {
  const deep = Array.from({ length: 70 }, (_, level) => `folder-${String(level).padStart(2, '0')}-name`).join('/')
  assert.ok(deep.length > 1000)
  const move = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, answer: false })
  move.type(deep)
  await move.enter()
  assert.equal(globalThis.__confirmations.length, 1)
  namesFolderOnce(globalThis.__confirmations[0], deep)
  assert.equal(globalThis.__confirmations[0].confirmLabel, 'Create and move')
  assert.deepEqual(move.moves, [])
})

test('a suggested folder renamed since the list was read is confirmed, never silently recreated', async () => {
  // The list still offers docs; the server has only guides now.
  const existing = ['data', 'data/raw', 'guides', 'guides/guides']
  const stale = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, existing, answer: false })
  stale.pick('docs')
  await flush()
  assert.equal(globalThis.__confirmations.length, 1)
  namesFolderOnce(globalThis.__confirmations[0], 'docs')
  assert.deepEqual(stale.moves, [])
  assert.equal(stale.done, 0)
  assert.equal(stale.refetched, 1, 'the list is read again')

  const sure = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, existing, answer: true })
  sure.pick('docs')
  await flush()
  assert.deepEqual(sure.moves, [['notes.md', 'docs']])
  assert.equal(sure.done, 1)
})

test('a folder missing from a partial, failed, or loading list still moves without asking', async () => {
  const entry = { name: 'notes.md', path: 'notes.md', type: 'file' }
  const lists = {
    partial: { data: { files: [{ path: 'docs/intro.md' }], truncated: true } },
    failed: { data: undefined, isError: true },
    loading: { data: undefined, isLoading: true },
  }
  for (const [kind, index] of Object.entries(lists)) {
    const move = openMove({ entry, index })
    move.type('data/raw')
    await move.enter()
    assert.deepEqual(globalThis.__confirmations, [], kind)
    assert.deepEqual(move.moves, [['notes.md', 'data/raw']], kind)
  }
  assert.match(openMove({ entry, index: lists.partial }).notes().join(' '), /Not every folder is listed/)
  assert.match(openMove({ entry, index: lists.failed }).notes().join(' '), /could not be listed/)
  // An existing empty folder is in no file list, and moves without asking too.
  const empty = openMove({ entry, existing: [...foldersOfFiles(FILES), 'empty'] })
  empty.type('empty')
  await empty.enter()
  assert.deepEqual(globalThis.__confirmations, [])
  assert.deepEqual(empty.moves, [['notes.md', 'empty']])
})

test('a long destination path wraps in full instead of ending in an ellipsis', () => {
  assert.equal(openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' } }).wraps(), true)
})

test('Enter on an empty field moves nothing; "/" is the top level', async () => {
  const entry = { name: 'intro.md', path: 'docs/intro.md', type: 'file' }
  const move = openMove({ entry })
  await move.enter()
  assert.deepEqual(move.moves, [])
  move.type('/')
  await move.enter()
  assert.deepEqual(globalThis.__confirmations, [])
  assert.deepEqual(move.moves, [['docs/intro.md', '']])
})

test('Escape from a folder button closes Move… without moving', () => {
  const move = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' } })
  move.escapeFromChoices()
  assert.equal(move.done, 1)
  assert.deepEqual(move.moves, [])
})
