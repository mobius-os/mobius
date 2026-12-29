import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProjectsDirectory } = await vite.ssrLoadModule('/src/components/Projects/ProjectsDirectory.jsx')

after(() => vite.close())
afterEach(() => { delete globalThis.localStorage })

const PROJECTS = [
  { id: 'b', name: 'Bravo', template: { name: 'LaTeX document' }, chats: [{ id: 'b1', has_messages: true }, { id: 'b2', has_messages: true }], updated_at: '2026-11-03T10:00:00Z', created_at: '2026-01-03T10:00:00Z' },
  { id: 'a', name: 'alpha', template: { name: 'Website' }, chats: [{ id: 'a1', has_messages: true }], updated_at: '2026-12-01T10:00:00Z', created_at: '2026-01-01T10:00:00Z' },
  { id: 'c', name: 'Charlie', template: { name: 'LaTeX document' }, chats: [], updated_at: '2026-10-01T10:00:00Z', created_at: '2026-01-02T10:00:00Z', pinned_at: '2026-12-02T10:00:00Z' },
]

function render(props = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectsDirectory, { projects: PROJECTS, templates: [], status: 'ready', ...props })))
}

// Each row's line, as text: a phone hides its type and "edited" by style alone.
const summaries = markup => [...markup.matchAll(/<small class="settings-item__sub">(.*?)<\/small>/g)].map(match => match[1].replace(/<[^>]+>/g, '')).join('\n')
const names = markup => [...markup.matchAll(/projects-collection__title"><strong class="settings-item__title">([^<]+)</g)].map(match => match[1])

test('pinned projects lead under Pinned and the rest follow by recent activity under Recent', () => {
  const markup = render()
  assert.deepEqual(names(markup), ['Charlie', 'alpha', 'Bravo'])
  assert.match(markup, /projects-directory__label">Pinned<[^]*Charlie[^]*projects-directory__label">Recent<[^]*alpha/)
  assert.match(summaries(markup), /^Website · 1 chat · edited .+$/m)
  assert.match(summaries(markup), /^LaTeX document · 2 chats · edited .+$/m)
})

test("a project's untouched blank chat is not counted as one of its chats", () => {
  const blank = { id: 'n1', title: 'New chat', has_messages: false }
  const markup = render({ projects: [
    { ...PROJECTS[1], chats: [blank] },
    { ...PROJECTS[0], chats: [blank, ...PROJECTS[0].chats] },
  ] })
  assert.match(summaries(markup), /^Website · edited .+$/m)
  assert.match(summaries(markup), /^LaTeX document · 2 chats · edited .+$/m)
})

test("a project's chat count follows the sidebar's live rows and pins, not the projects list's stale rows", () => {
  // The projects list still has a started chat as blank; the live chat list
  // already knows it has messages, or is working. A pinned blank is listed too.
  const stale = { id: 'n1', has_messages: false }
  const live = new Map([['n1', { id: 'n1', has_messages: true }], ['w1', { id: 'w1', running: true }]])
  const markup = render({
    projects: [
      { ...PROJECTS[1], chats: [stale] },
      { ...PROJECTS[0], chats: [{ id: 'w1', has_messages: false }, { id: 'p1', has_messages: false }] },
    ],
    liveChatById: live,
    pinnedChatIds: new Set(['p1']),
  })
  assert.match(summaries(markup), /^Website · 1 chat · edited .+$/m)
  assert.match(summaries(markup), /^LaTeX document · 2 chats · edited .+$/m)
})

test('a saved Name sort orders the unpinned projects alphabetically under Other projects', () => {
  globalThis.localStorage = { getItem: () => 'name', setItem() {} }
  const markup = render()
  assert.deepEqual(names(markup), ['Charlie', 'alpha', 'Bravo'])
  assert.match(markup, /projects-directory__label">Other projects</)
  globalThis.localStorage = { getItem: () => 'created', setItem() {} }
  assert.deepEqual(names(render()), ['Charlie', 'Bravo', 'alpha'])
  assert.match(summaries(render()), /^LaTeX document · 2 chats · created .+$/m)
})

test('a project shows Needs you when one of its chats waits for the owner, else Working while one runs', () => {
  const markup = render({
    liveStates: new Map([['b', 'needs'], ['a', 'working']]),
  })
  assert.match(markup, /Bravo<\/strong><\/span><small class="settings-item__sub projects-collection__live projects-collection__live--needs">[^]*?Needs you</)
  assert.match(markup, /alpha<\/strong><\/span><small class="settings-item__sub projects-collection__live projects-collection__live--working">[^]*?Working</)
  assert.doesNotMatch(markup, /Charlie<\/strong><\/span><small class="settings-item__sub projects-collection__live/)
})

test('the sort control appears only when there is more than one project to order', () => {
  assert.match(render(), /aria-label="Sort projects"/)
  assert.doesNotMatch(render({ projects: [PROJECTS[0]] }), /aria-label="Sort projects"/)
})

test('a project someone else is in carries a small sign, and no other does', () => {
  const markup = render({ projects: [{ ...PROJECTS[0], shared: true }, { ...PROJECTS[1], shared: false }] })
  assert.match(markup, /Bravo<\/strong><svg[^>]*aria-label="Shared"/)
  assert.equal(markup.match(/aria-label="Shared"/g).length, 1)
})
