// A project's Changes: the versions Möbius saves by itself.
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { ProjectVersionList, ProjectVersionView } = await vite.ssrLoadModule('/src/components/Projects/ProjectHistory.jsx')
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx')
const { default: ProjectWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ProjectWorkspace.jsx')
const { asideText, clashText, listedVersions, undoNote, versionDetail } = await vite.ssrLoadModule('/src/lib/projectHistory.js')

after(() => vite.close())

const file = (path, status = 'modified', additions = 1, deletions = 0) => ({ path, status, additions, deletions })
const version = (id, fields) => ({
  id, title: 'Edited index.html', at: 1_797_900_000, authors: [{ name: 'Lea', you: true, agent: false }],
  first: false, undoes: null, undone_by: null, file_count: fields.files.length, ...fields,
})
const ORDER = version('a', { title: 'Added an order form', authors: [{ name: 'Lea', you: true, agent: true }], files: [file('index.html'), file('pages/order.html', 'added', 8), file('logo.png', 'added', null, null)] })
const EDIT = version('b', { files: [file('index.html', 'modified', 1, 1)], undone_by: 'c' })
const UNDID = version('c', { title: 'Undid: Edited index.html', undoes: 'b', files: [file('index.html')] })
const FIRST = version('d', { title: 'The project so far', first: true, files: [file('index.html', 'added')] })
const history = { data: { pages: [{ recorded: true, versions: [UNDID, ORDER, EDIT, FIRST], more: false }] }, isSuccess: true }
const undo = { busy: '', note: null, toggle() {}, dismiss() {} }

const render = (element, seed = () => {}) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  seed(client)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client }, element))
}

test('an undone change is one struck-out row, not a second one', () => {
  assert.deepEqual(listedVersions(history.data.pages).map(row => row.id), ['a', 'b', 'd'])
  const markup = render(React.createElement(ProjectVersionList, { history, activeId: 'a', showFiles: true, undo, onOpen() {} }))
  assert.doesNotMatch(markup, /Undid:/)
  assert.match(markup, /project-versions__row--undone[^]*?>Edited index.html<\/span><small>Undone</)
  assert.match(markup, /aria-label="Put back Edited index.html"/)
  assert.match(markup, /aria-label="Undo Added an order form"/)
  // What the project held at the start cannot be undone.
  assert.doesNotMatch(markup, /(Undo|Put back) The project so far/)
  // The open one lists its files.
  assert.match(markup, /title="pages\/order.html"/)
})

test('a row says whose change it is and where, without repeating its title', () => {
  assert.equal(versionDetail(ORDER), 'Your agent · order.html and 2 more')
  assert.equal(versionDetail({ ...EDIT, undone_by: null }), 'You')
  assert.equal(versionDetail(FIRST), '1 file')
  // In a shared project, everyone who changed its files.
  const by = (...authors) => versionDetail({ ...EDIT, undone_by: null, authors })
  const mia = { name: 'Mia', you: false, agent: false }
  assert.equal(by(mia), 'Mia')
  assert.equal(by({ name: '@lea', you: false, agent: true }), '@lea’s agent')
  assert.equal(by(mia, { name: 'Lea', you: true, agent: true }), 'Your agent and Mia')
  assert.equal(by(mia, { ...mia, name: 'Zoe' }, { ...mia, name: 'Ana' }), 'Mia and 2 others')
})

test('someone who may only look is not offered Undo', () => {
  const list = React.createElement(ProjectVersionList, { history, undo, canUndo: false, onOpen() {} })
  assert.doesNotMatch(render(list), /aria-label="(Undo|Put back)/)
})

test('an agent at work shows as such, with nothing to undo yet', () => {
  const markup = render(React.createElement(ProjectVersionList, {
    history: { data: { pages: [] }, isSuccess: true }, working: [{ id: 'c1', title: 'Contact page' }], undo, onOpen() {},
  }))
  assert.match(markup, />Contact page<\/span><small>Your agent is working</)
  assert.doesNotMatch(markup, /Undo/)
})

test('a refused undo names what stands in the way, beside its change', () => {
  assert.equal(
    clashText({ paths: ['index.html'], titles: ['Renamed the links'] }),
    '“Renamed the links” later changed the same lines in index.html, so nothing was undone. Undo the later change first, or ask your agent to undo only this one.',
  )
  // Later work that is no version of its own, or that took a file's place.
  assert.equal(clashText({ paths: ['a.txt', 'b.txt'] }), 'The same lines in 2 files have changed since, so nothing was undone. Ask your agent to undo only this one.')
  assert.equal(clashText({ taken: { 'docs/a.txt': 'docs' } }), '“docs” is now in the way of docs/a.txt, so nothing was undone. Move or rename it first.')
  assert.equal(clashText({ taken: { 'a.txt': 'a.txt' } }), 'Something else is now at a.txt, so nothing was undone. Move or rename it first.')
  const view = note => render(
    React.createElement(ProjectVersionView, { projectId: 'p1', versionId: 'a', history, undo: { ...undo, note }, onOpenFile() {} }),
    client => {
      client.setQueryData(['projects', 'history', 'p1', 'version', 'a'], ORDER)
      client.setQueryData(['projects', 'version-diff', 'p1', 'a', 'index.html'], { patch: 'diff --git a/index.html b/index.html\n--- a/index.html\n+++ b/index.html\n@@ -1 +1 @@\n-one\n+two\n' })
    },
  )
  assert.match(view({ id: 'a', text: 'Later work is there.' }), /role="alert"><p>Later work is there.</)
  const markup = view({ id: 'b', text: 'Later work is there.' })
  assert.doesNotMatch(markup, /Later work is there/)
  // The files are the shared change viewer's cards, the first one open.
  assert.match(markup, /class="file-diff-list"/)
  assert.match(markup, /aria-expanded="true"[^]*?basename">index.html</)
  assert.match(markup, /file-diff-list__kind">new</)
  assert.match(markup, /aria-label="Open index.html"/)
  assert.doesNotMatch(markup, /@@/)
})

test('an undo says when nothing was left to do, and which files it could not change', () => {
  assert.equal(undoNote(ORDER, { version: 'u', changed: 3, missed: [] }), '')
  assert.equal(undoNote(ORDER, { version: null, changed: 0, missed: [] }), 'Already undone: the project’s files no longer have this change.')
  assert.equal(undoNote(EDIT, { version: null, changed: 0, missed: [] }), 'Already put back: the project’s files have this change.')
  assert.equal(undoNote(ORDER, { version: 'u', changed: 2, missed: ['a.txt'] }), 'a.txt couldn’t be changed, so this is only partly undone. Try again in a moment.')
  assert.equal(undoNote(EDIT, { version: null, changed: 0, missed: ['a', 'b', 'c', 'd'] }), 'a, b and 2 more files couldn’t be changed, so nothing was put back. Try again in a moment.')
})

test('files that only began or stopped being kept are named apart, and alone leave nothing to undo', () => {
  assert.equal(asideText(ORDER), '')
  assert.equal(asideText({ aside: ['a', 'b', 'c'], aside_count: 5 }), 'Möbius started or stopped keeping changes to a, b, c and 2 more here. Undo leaves those files as they are.')
  const alone = version('e', { title: 'Changed which files are kept: big.csv', files: [], aside: ['big.csv'], aside_count: 1 })
  const list = { data: { pages: [{ recorded: true, versions: [alone], more: false }] }, isSuccess: true }
  assert.doesNotMatch(render(React.createElement(ProjectVersionList, { history: list, undo, onOpen() {} })), /aria-label="Undo/)
  const view = render(
    React.createElement(ProjectVersionView, { projectId: 'p1', versionId: 'e', history: list, undo, onOpenFile() {} }),
    client => client.setQueryData(['projects', 'history', 'p1', 'version', 'e'], alone),
  )
  assert.match(view, /changes to big.csv here. Undo leaves that file as it is/)
  assert.doesNotMatch(view, /undo-2/)
})

test('the list says when low storage stops new changes from being saved', () => {
  const list = paused => render(React.createElement(ProjectVersionList, {
    history: { data: { pages: [{ recorded: true, paused, versions: [], more: false }] }, isSuccess: true }, undo, onOpen() {},
  }))
  assert.match(list(true), /Storage is low, so new changes aren’t being saved here right now/)
  assert.doesNotMatch(list(true), /appear here by themselves/)
  assert.match(list(false), /appear here by themselves/)
})

test('saved versions replace turning history on; a repository of its own adds what is not committed', () => {
  const finder = status => render(
    React.createElement(ProjectFinder, { projectId: 'p1', projectName: 'Bakery', file: null, onOpenFile() {}, explorerView: 'changes', versions: 'VERSIONS' }),
    client => client.setQueryData(['projects', 'git', 'p1', 'status'], status),
  )
  assert.doesNotMatch(finder({ available: false, repository_scope: null }), /Turn on|History is off/)
  const workspace = recorded => render(
    React.createElement(ProjectWorkspace, { project: { id: 'p1', name: 'Bakery', chats: [] }, requestedTab: { tab: 'results', key: 1 } }),
    client => {
      client.setQueryData(['projects', 'history', 'p1', 'list'], { pages: [{ recorded, versions: [], more: false }], pageParams: [null] })
      client.setQueryData(['projects', 'git', 'p1', 'status'], { available: true, repository_scope: 'shared', changes: [], counts: { untracked: 2 } })
    },
  )
  assert.match(workspace(true), /drawer__item-text">Changes</)
  assert.doesNotMatch(workspace(true), /2 changed/)
  assert.match(workspace(false), /2 changed/)
})

test('a member of a shared project has its Changes too', () => {
  const markup = render(
    React.createElement(ProjectWorkspace, {
      project: { id: 'remote-p1', name: 'Bakery', chats: [] }, membership: { role: 'maintainer', memberId: 'm1', members: [] },
      requestedTab: { tab: 'results', key: 1 },
    }),
    client => client.setQueryData(['projects', 'history', 'remote-p1', 'list'], { pages: [{ recorded: true, versions: [], more: false }], pageParams: [null] }),
  )
  assert.match(markup, /drawer__item-text">Changes</)
})
