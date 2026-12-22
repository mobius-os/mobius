// A private project's Changes: the versions Möbius saves by itself.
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
const { clashText, listedVersions, versionDetail } = await vite.ssrLoadModule('/src/lib/projectHistory.js')

after(() => vite.close())

const file = (path, status = 'modified', additions = 1, deletions = 0) => ({ path, status, additions, deletions })
const version = (id, fields) => ({
  id, title: 'Edited index.html', at: 1_797_900_000, actor_key: 'owner', actor_name: 'Lea', chat_id: null,
  first: false, undoes: null, undone_by: null, file_count: fields.files.length, ...fields,
})
const ORDER = version('a', { title: 'Added an order form', chat_id: 'c1', files: [file('index.html'), file('pages/order.html', 'added', 8), file('logo.png', 'added', null, null)] })
const EDIT = version('b', { files: [file('index.html', 'modified', 1, 1)], undone_by: 'c' })
const UNDID = version('c', { title: 'Undid: Edited index.html', undoes: 'b', files: [file('index.html')] })
const FIRST = version('d', { title: 'The project so far', first: true, files: [file('index.html', 'added')] })
const history = { data: { pages: [{ recorded: true, versions: [UNDID, ORDER, EDIT, FIRST], more: false }] }, isSuccess: true }
const undo = { busy: '', refused: null, toggle() {}, dismiss() {} }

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
  const view = refused => render(
    React.createElement(ProjectVersionView, { projectId: 'p1', versionId: 'a', history, undo: { ...undo, refused }, onOpenFile() {} }),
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
