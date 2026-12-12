// The Files area of a project: the tree's filter, the name row, file search
// coverage, and the Finder's file actions (ProjectFileTree, ProjectSearch,
// ProjectFinder).
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProjectFileTree, CODE_EXTS, ProjectNameRow } = await vite.ssrLoadModule('/src/components/Projects/ProjectFileTree.jsx')
const { TEXT_EXTS } = await vite.ssrLoadModule('/src/components/Projects/ProjectSearch.jsx')
const { default: ProjectFinder, alreadyExists } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx')
const { folderAfterToggle } = await vite.ssrLoadModule('/src/lib/projectFinderNav.js')
after(() => vite.close())

const ROOT = [
  { name: 'data', path: 'data', type: 'directory' },
  { name: 'emptydir', path: 'emptydir', type: 'directory' },
  { name: 'newdir', path: 'newdir', type: 'directory' },
  { name: 'readme.md', path: 'readme.md', type: 'file' },
]

function renderTree(treeProps) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const source = {
    filesKey: path => ['projects', 'files', 'p', path],
    files: async () => { throw new Error('no network in this test') },
  }
  client.setQueryData(source.filesKey('newdir'), { entries: [{ name: 'zebra.txt', path: 'newdir/zebra.txt', type: 'file' }] })
  client.setQueryData(source.filesKey('data'), { entries: [{ name: 'items.jsonl', path: 'data/items.jsonl', type: 'file' }] })
  client.setQueryData(source.filesKey('emptydir'), { entries: [] })
  const tree = { source, filter: '', expanded: new Set(), toggle() {}, readOnly: false, busy: false, gitChanges: [], ...treeProps }
  const rootQuery = { data: { entries: ROOT }, isLoading: false, isError: false, refetch() {} }
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectFileTree, { tree, rootQuery })))
}

test('a filter keeps only the folders holding a match, opened, and no "No matches" rows', () => {
  const markup = renderTree({ filter: 'zeb', filterFolders: new Set(['newdir']) })
  assert.match(markup, /title="newdir"[^>]*aria-expanded="true"/)
  assert.match(markup, />zebra\.txt</)
  assert.doesNotMatch(markup, /title="data"|title="emptydir"|readme\.md/)
  assert.doesNotMatch(markup, /No matches/)
})

test('while the file index loads a filter opens nothing; when it cannot tell, every folder opens', () => {
  const loading = renderTree({ filter: 'zeb', filterFolders: undefined })
  assert.match(loading, /title="data"[^>]*aria-expanded="false"/)
  assert.doesNotMatch(loading, />zebra\.txt</)
  const unknown = renderTree({ filter: 'zeb', filterFolders: null })
  assert.match(unknown, /title="emptydir"[^>]*aria-expanded="true"/)
  assert.match(unknown, />zebra\.txt</)
})

test('a new file or upload over an existing name is told apart from a conflicting edit', () => {
  // The server answers a write over an existing name as a revision conflict
  // against "no file".
  assert.equal(alreadyExists({ code: 'file_revision_conflict', detail: { expected_revision: null } }), true)
  assert.equal(alreadyExists({ code: 'file_revision_conflict', detail: {} }), true)
  // An edit that lost a race with another writer is a different conflict.
  assert.equal(alreadyExists({ code: 'file_revision_conflict', detail: { expected_revision: 'r1' } }), false)
  assert.equal(alreadyExists({ code: 'other' }), false)
  assert.equal(alreadyExists(undefined), false)
})

test('closing a folder stops it being where new files go', () => {
  // Opening a folder makes it the place.
  assert.equal(folderAfterToggle('', 'data', false), 'data')
  // Closing it, or a folder around the place, hands that to the folder around it.
  assert.equal(folderAfterToggle('data', 'data', true), '')
  assert.equal(folderAfterToggle('data/raw/2024', 'data/raw', true), 'data')
  // Closing an unrelated folder leaves the place alone ('data2' is not in 'data').
  assert.equal(folderAfterToggle('data2', 'data', true), 'data2')
  assert.equal(folderAfterToggle('notes', 'data', true), 'notes')
})

test('search reads line-oriented data and notebooks; they read as code with line numbers', () => {
  for (const ext of ['jsonl', 'tsv', 'ipynb']) assert.ok(TEXT_EXTS.has(ext), ext)
  assert.ok(CODE_EXTS.has('jsonl'))
})

test('Move… names the item, and an empty destination is the top level', () => {
  const markup = renderToStaticMarkup(React.createElement(ProjectNameRow, {
    label: 'Move notes.md to folder', value: '', placeholder: 'the top level', submitLabel: 'Move',
    allowEmpty: true, prefix: 'notes.md to', onChange() {}, onSubmit() {}, onCancel() {},
  }))
  assert.match(markup, /class="project-name-row__prefix"[^>]*>notes\.md to</)
  assert.match(markup, /placeholder="the top level"/)
  // Naming has no submit button: Enter saves, Escape or the ✕ cancels.
  assert.doesNotMatch(markup, /type="submit"/)
  assert.match(markup, /enterKeyHint="done"/)
  assert.match(markup, /class="project-name-row__cancel" aria-label="Cancel"/)
})


// A project's Finder on its own page, or showing `file` inside a project.
function renderFinder({ sourceId = 'project-1', status, ...props } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const fileSource = {
    id: sourceId,
    readOnly: false,
    filesKey: path => ['projects', 'files', sourceId, path],
    gitStatusKey: () => ['projects', 'git', sourceId, 'status'],
    gitDiffKey: path => ['projects', 'git', sourceId, 'diff', path],
    files: async () => { throw new Error('no network in this test') },
    gitStatus: async () => { throw new Error('no network in this test') },
    gitDiff: async () => { throw new Error('no network in this test') },
    readFile: async () => { throw new Error('no network in this test') },
    commitGit: async () => ({}),
  }
  client.setQueryData(fileSource.filesKey(''), { entries: ROOT })
  if (status) client.setQueryData(fileSource.gitStatusKey(), status)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectFinder, { projectId: 'project-1', projectName: 'Garden', fileSource, ...props })))
}

const changed = changes => ({
  available: true,
  repository_scope: 'project',
  branch: 'main',
  head: 'abc1234',
  changes,
  counts: { [changes[0].status]: changes.length },
})

test('the view switch shows only with something to switch to', () => {
  const inProject = { file: 'readme.md', onOpenFile() {}, openFiles: ['readme.md'] }
  // Only the file's changes to show, and they are not chosen: no switch.
  const plain = renderFinder({ ...inProject, status: changed([{ path: 'readme.md', status: 'modified' }]) })
  assert.match(plain, /<strong>readme\.md<\/strong>/)
  assert.doesNotMatch(plain, /project-finder__view-switch/)
  // A removed file opens on its changes: the switch is there to show them.
  const removed = renderFinder({ ...inProject, status: changed([{ path: 'readme.md', status: 'deleted' }]) })
  assert.match(removed, /class="project-finder__view-switch" role="group" aria-label="File view"/)
  assert.match(removed, /aria-pressed="true"[^>]*>Changes</)
})

test('a member committing is told the owner publishes; the owner is not told about her own publishing', () => {
  const status = changed([{ path: 'readme.md', status: 'modified' }])
  const member = renderFinder({ sourceId: 'member:7', status })
  assert.match(member, /Commit locally/)
  assert.match(member, /<small>The owner controls publishing separately\.<\/small>/)
  const owner = renderFinder({ sourceId: 'project-1', status })
  assert.match(owner, /Commit locally/)
  assert.doesNotMatch(owner, /The owner controls publishing separately/)
})
