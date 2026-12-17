// Editing a project's files on a phone: long lines wrap in the editor, saved
// changes read inline, the file header names the file once, and Move… picks a
// folder instead of quietly creating one from a typo (CodeEditor,
// ProjectFinder, ProjectFileTree).
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { HOOK_SHIM, elementsOf, flush, shimHooksFor } from './componentHooksHarness.mjs'
import { foldersOfFiles, moveChoices, typedFolder } from '../projectFinderNav.js'

const hooks = shimHooksFor({
  '/components/Projects/ProjectFileTree.jsx?hooks': {
    // The folder list comes from the project's file index; the test sets it.
    './ProjectSearch.jsx': 'export const useProjectFileIndex = () => globalThis.__projectFileIndex',
    // Möbius's own confirmation, answered by the test.
    '../../lib/confirmDialog.js': 'export const confirmDialog = async question => { globalThis.__confirmations.push(question); return globalThis.__confirmAnswer }',
  },
})
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { default: CodeEditor, wrapsLines } = await vite.ssrLoadModule('/src/components/Projects/CodeEditor.jsx')
const { default: ProjectFinder, diffLayoutFor } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx')
const { ProjectMoveRow } = await vite.ssrLoadModule('/src/components/Projects/ProjectFileTree.jsx?hooks')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
after(() => vite.close())
afterEach(() => {
  delete globalThis.__projectFileIndex
  delete globalThis.__confirmations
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

test('until the editor loads, its plain text box wraps the same way', () => {
  const box = props => renderToStaticMarkup(React.createElement(CodeEditor, { value: 'x', label: 'Edit', ...props }))
  assert.match(box({ ext: 'md' }), /<textarea[^>]*wrap="soft"/)
  assert.match(box({ ext: 'js' }), /<textarea[^>]*wrap="off"/)
  assert.match(box({ ext: 'js', narrow: true }), /<textarea[^>]*wrap="soft"/)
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

// ── The file header names the file once ─────────────────────────────────────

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

test('the file header shows a path only for a file inside a folder', () => {
  const top = renderOpenFile('notes.md')
  assert.match(top, /<strong>notes\.md<\/strong>/)
  assert.doesNotMatch(top, /<small>notes\.md<\/small>/)
  const nested = renderOpenFile('docs/notes.md')
  assert.match(nested, /<strong>notes\.md<\/strong><small>docs\/notes\.md<\/small>/)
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

function openMove({ entry, answer = false }) {
  globalThis.__projectFileIndex = { data: { files: FILES, truncated: false }, isLoading: false }
  globalThis.__confirmations = []
  globalThis.__confirmAnswer = answer
  const moves = []
  let done = 0
  const tree = { source: {}, busy: false, onMove: async (item, folder) => { moves.push([item.path, folder]); return true } }
  const view = renderHook(() => ProjectMoveRow({ entry, depth: 0, tree, onDone: () => { done += 1 } }))
  const elements = () => elementsOf(view.result.current)
  const field = () => elements().find(element => element.props.onSubmit)
  return {
    moves,
    get done() { return done },
    choices: () => elements().filter(element => element.type === 'button').map(button => elementsOf(button.props.children).find(child => child.props.className === 'project-tree__name').props.children),
    pick: label => elements().filter(element => element.type === 'button')
      .find(button => elementsOf(button.props.children).some(child => child.props.children === label)).props.onClick(),
    type: value => field().props.onChange(value),
    escapeFromChoices: () => elements().find(element => element.props.role === 'group').props.onKeyDown({ key: 'Escape', stopPropagation() {} }),
    enter: async () => { await field().props.onSubmit({ preventDefault() {} }); await flush() },
  }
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
  assert.match(globalThis.__confirmations[0].title, /new folder “docs\/gudies”/)
  assert.deepEqual(move.moves, [])
  assert.equal(move.done, 0)

  const sure = openMove({ entry: { name: 'notes.md', path: 'notes.md', type: 'file' }, answer: true })
  sure.type('docs/gudies')
  await sure.enter()
  assert.deepEqual(sure.moves, [['notes.md', 'docs/gudies']])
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
