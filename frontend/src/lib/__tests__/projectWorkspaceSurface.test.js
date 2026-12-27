import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ArtifactWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ArtifactWorkspace.jsx')
const { projectQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { default: ProjectWorkspace } = await vite.ssrLoadModule(
  '/src/components/Projects/ProjectWorkspace.jsx',
)
const { default: ProjectFinder } = await vite.ssrLoadModule('/src/components/Projects/ProjectFinder.jsx')
const { default: ChatLandingGreeting } = await vite.ssrLoadModule('/src/components/ChatView/ChatLandingGreeting.jsx')

after(() => vite.close())

// A file the shell asks to open (search, a link) opens as the project's tab.
const OPEN_FILE = { tab: 'file:notes.md', key: 1 }
// A project of one person heads its one list of chats plainly.
const CHATS_HEADING = '<span>Chats</span></h2>'
// The shell asking the project to show its Results page.
const RESULTS = { requestedTab: { tab: 'results', key: 1 } }

function sidebarOf(markup) {
  return markup.slice(markup.indexOf('class="project-nav"'), markup.indexOf('</nav>'))
}

// The project's files on their own: the tree and its explorer, which a project
// draws into its sidebar (a portal that server rendering does not reach).
function renderFinder(props = {}, status, rootEntries) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  if (status) client.setQueryData(['projects', 'git', 'project-1', 'status'], status)
  if (rootEntries) client.setQueryData(['projects', 'files', 'project-1', ''], { entries: rootEntries })
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectFinder, { projectId: 'project-1', projectName: 'Research notes', ...props })))
}

function renderWorkspace(props = {}, status, projectFields = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  if (status) client.setQueryData(['projects', 'git', 'project-1', 'status'], status)
  const project = {
    id: 'project-1',
    name: 'Research notes',
    project_type: 'blank',
    chats: [],
    ...projectFields,
  }
  return renderToStaticMarkup(
    React.createElement(
      QueryClientProvider,
      { client },
      React.createElement(ProjectWorkspace, {
        project,
        ...props,
        onCreateChat() {},
        onDelete() {},
        onOpenArtifact() {},
        onOpenChat() {},
        onRename() {},
      }),
    ),
  )
}

test('the project sidebar lists New chat, Files, Artifacts, then Chats, beside the Artifacts page', () => {
  const markup = renderWorkspace({ onBack() {} })
  // No project tabs open yet, and nobody else's chats to tell apart.
  assert.doesNotMatch(markup, /aria-label="Project tabs"/)
  const sidebar = sidebarOf(markup)
  // The way out of the project is the chevron alone, beside the project's name.
  assert.match(sidebar, /class="project-nav__header"><div class="back-title"><button type="button" class="back-link" aria-label="Back to Projects"><svg(?:(?!<span)[^])*?<\/svg><\/button><button type="button" class="project-nav__title"[^>]*>Research notes</)
  assert.doesNotMatch(sidebar.slice(0, sidebar.indexOf('project-nav__track')), /project-identity-icon/)
  const order = ['>New chat<', '>Files<', 'Artifacts<span class="icon-strip__count">', CHATS_HEADING].map(label => sidebar.indexOf(label))
  assert.ok(order.every(index => index >= 0), String(order))
  assert.deepEqual([...order].sort((a, b) => a - b), order)
  // New chat is an action, never a place: like the Möbius sidebar's, it is never highlighted.
  assert.match(sidebar, /class="drawer__item project-nav__row drawer__item--new"><span class="drawer__item-icon" aria-hidden="true">.*?<\/span><span class="drawer__item-text">New chat</)
  // Until its first chat opens, the page shows a new Möbius chat's empty state.
  const page = markup.slice(markup.indexOf('</nav>'))
  assert.match(page, /What&#x27;s on your mind\?/)
  assert.doesNotMatch(page, /role="tablist"|project-finder/)
  assert.doesNotMatch(renderWorkspace(), /back-link/)
})

test('the project shows its chats, artifacts, Files and the Artifacts page as its own tabs', () => {
  const markup = renderWorkspace({
    requestedTab: { tab: 'chat:plan', key: 1 },
    pinnedChatIds: new Set(),
    chatActions: { onPin() {}, onSetArchived() {}, onRename() {}, onDelete() {} },
    renderChat: (chatId, { active }) => React.createElement('div', { className: 'chat-probe' }, `${chatId}:${active}`),
  }, undefined, { chats: [{ id: 'plan', title: 'Plan', has_messages: true }] })
  const strip = markup.slice(markup.indexOf('<div class="shell__tabstrip project-tabs__strip"'), markup.indexOf('project-tabs__body'))
  assert.match(strip, /class="shell__tabstrip project-tabs__strip" role="tablist" aria-label="Project tabs"/)
  assert.match(strip, /class="shell__tab shell__tab--active" data-kind="chat"[^]*?>Plan</)
  assert.match(markup, /class="chat-probe">plan:true</)
  // The chat in front is the sidebar's current chat.
  assert.match(sidebarOf(markup), /drawer__item project-chat-row drawer__item--active" aria-current="page"/)
  const results = renderWorkspace(RESULTS)
  assert.match(results, /data-kind="page"[^]*?>Artifacts</)
  assert.match(results.slice(results.indexOf('project-tabs__body')), />Artifacts<\/h2>/)
  assert.match(sidebarOf(results), /class="drawer__apps-card-open" aria-current="page"[^]*?>Artifacts</)
})

test('open project settings leave their sidebar row without a highlight', () => {
  const sidebar = sidebarOf(renderWorkspace({ requestedTab: { tab: 'settings', key: 1 } }))
  assert.match(sidebar, /class="drawer__item drawer__item--settings project-nav__settings" aria-label="Project settings" aria-current="page"/)
  assert.doesNotMatch(sidebar, /--active/)
})

test('Files steps the sidebar into the project\'s files, and an open file is one of its tabs', () => {
  const markup = renderWorkspace({ requestedTab: OPEN_FILE })
  // One level in is only where the tree draws; the header above names it.
  const inside = markup.slice(markup.indexOf('project-nav__level--in'))
  assert.match(inside, /^project-nav__level--in"[^>]*><div class="project-nav__sub"><div class="project-nav__files"/)
  const strip = markup.slice(markup.indexOf('<div class="shell__tabstrip project-tabs__strip"'), markup.indexOf('project-tabs__body'))
  assert.match(strip, /class="shell__tab shell__tab--active" data-kind="file"[^]*?>notes.md</)
  // The open file is the Finder's pane; its tree is not on the page.
  assert.match(markup, /class="project-finder project-finder--in-project"/)
  assert.doesNotMatch(markup, /class="project-finder__explorer"/)
  assert.doesNotMatch(markup, /project-workspace__header|project-workspace__bar/)
  assert.doesNotMatch(markup, /Actions for Research notes/)
  assert.doesNotMatch(markup, /project-build-button/)
})

test('in Files and Changes the sidebar has one way back, a step at a time', () => {
  const header = files => {
    const saved = JSON.stringify({ tabs: [], activeTab: '', files })
    globalThis.sessionStorage = { getItem: () => saved, setItem() {}, removeItem() {} }
    try {
      const markup = renderWorkspace({ onBack() {} })
      assert.equal(markup.match(/back-link/g).length, 1)
      return markup.slice(markup.indexOf('project-nav__header'), markup.indexOf('project-nav__track'))
    } finally { delete globalThis.sessionStorage }
  }
  assert.match(header('files'), /aria-label="Back to Research notes"[^]*<strong>Files<\/strong>/)
  assert.match(header('changes'), /aria-label="Back to Files"[^]*<strong>Changes<\/strong>/)
})

test('a file explorer on a page of its own keeps filtering and creation in one row above the tree', () => {
  const markup = renderFinder()
  assert.match(markup, /class="project-finder__explorer"/)
  assert.match(markup, /aria-label="Research notes workspace"/)
  const bar = markup.slice(markup.indexOf('project-finder__bar'), markup.indexOf('project-finder__list'))
  assert.match(bar, /placeholder="Filter files"/)
  assert.match(bar, /aria-label="Add to Files"[^>]*aria-haspopup="menu"/)
})


test('project chat rows are the Möbius sidebar rows whose actions open only on request', () => {
  const markup = renderWorkspace({
    project: {
      id: 'project-chats',
      name: 'Research notes',
      chats: [
        { id: 'used', title: 'Plan', has_messages: true },
        { id: 'blank', title: '', has_messages: false },
        { id: 'filed', title: 'Old', has_messages: true, archived_at: '2026-10-01T00:00:00Z' },
        { id: 'live', title: '', has_messages: false },
        { id: 'asks', title: 'Needs a choice', has_messages: true },
      ],
    },
    liveChatById: new Map([['live', { id: 'live', title: 'Draft outline', has_messages: true, running: true }]]),
    pinnedChatIds: new Set(),
    ownerInputChatIds: new Set(['asks']),
    chatActions: { onPin() {}, onSetArchived() {}, onRename() {}, onDelete() {} },
  })
  const chats = markup.slice(markup.indexOf('class="project-nav__chats"'))
  // The untouched blank stays out, as in the Möbius sidebar.
  assert.equal((chats.match(/class="drawer__item project-chat-row"/g) || []).length, 4)
  assert.doesNotMatch(chats, /drawer__item-text">New chat</)
  assert.match(chats, /drawer__item-text">Old<\/span><small class="project-chat-row__status">Archived<\/small>/)
  assert.match(chats, /drawer__item-text">Draft outline<\/span><span class="drawer__status-slot"><span class="drawer__streaming-dot"/)
  assert.match(chats, /drawer__item-text">Needs a choice<\/span><span class="drawer__status-slot"><span class="drawer__attention-diamond[^"]*" role="img" aria-label="Your input is needed"/)
  assert.doesNotMatch(markup, /role="menu"/)
})

test('pinned chats have their own section under Artifacts, in pin order, and leave the chats list', () => {
  const chats = ['saving', 'first', 'second', 'plain'].map(id => ({ id, title: id, has_messages: true }))
  // Dragging a pin moves it by microseconds; one still being saved has no time yet.
  const pinnedAt = { saving: null, first: '2026-07-25T10:00:00.000002', second: '2026-07-25T10:00:00.000001' }
  const render = pinned => sidebarOf(renderWorkspace({
    project: { id: 'project-pins', name: 'Research notes', chats: [...chats, { id: 'filed', title: 'filed', has_messages: true, archived_at: '2026-10-01T00:00:00Z' }] },
    pinnedChatIds: new Set(pinned),
    liveChatById: new Map(Object.entries(pinnedAt).map(([id, at]) => [id, { id, has_messages: true, pinned_at: at }])),
    chatActions: { onPin() {}, onSetArchived() {}, onRename() {}, onDelete() {} },
  }))
  const titles = markup => [...markup.matchAll(/project-chat-row"[^]*?drawer__item-text">([^<]*)</g)].map(match => match[1])
  // An archived chat stays in the list even while pinned; other projects' pins are not this one's.
  const sidebar = render(['saving', 'elsewhere', 'first', 'second', 'filed'])
  const [start, end] = [sidebar.indexOf('id="project-pinned-project-pins"'), sidebar.indexOf(CHATS_HEADING)]
  assert.ok(sidebar.indexOf('Artifacts<span') < start && start < end)
  assert.match(sidebar.slice(start, end), /class="drawer__label drawer__label--section"[^]*?<span>Pinned<\/span><span class="drawer__section-count">3<\/span>/)
  assert.deepEqual(titles(sidebar.slice(start, end)), ['second', 'first', 'saving'])
  assert.deepEqual(titles(sidebar.slice(end)), ['plain', 'filed'])
  assert.match(render([]), /<section class="project-nav__chats" aria-labelledby="project-pinned-project-pins" hidden="">/)
})

test('a project\'s chats sit under the Möbius sidebar\'s date headings, newest first', () => {
  const daysAgo = days => { const day = new Date(); day.setHours(12, 0, 0, 0); day.setDate(day.getDate() - days); return day.toISOString() }
  const chat = (id, days) => ({ id, title: id, has_messages: true, activity_at: daysAgo(days) })
  const sidebar = sidebarOf(renderWorkspace({
    project: { id: 'project-dates', name: 'Research notes', chats: [chat('old', 30), chat('week', 3), chat('pinned', 0), chat('revived', 20), chat('yesterday', 1)] },
    // A chat just written in moves up before the project's own list is reread.
    liveChatById: new Map([['revived', chat('revived', 0)]]),
    pinnedChatIds: new Set(['pinned']),
    chatActions: { onPin() {}, onSetArchived() {}, onRename() {}, onDelete() {} },
  }))
  const list = sidebar.slice(sidebar.indexOf(CHATS_HEADING))
  const order = [...list.matchAll(/drawer__date-toggle-text">([^<]*)<|project-chat-row"[^]*?drawer__item-text">([^<]*)</g)].map(match => match[1] || match[2])
  assert.deepEqual(order, ['Today', 'revived', 'Yesterday', 'yesterday', 'This week', 'week', 'Earlier', 'old'])
  // Pinned chats have no date headings.
  assert.doesNotMatch(sidebar.slice(0, sidebar.indexOf(CHATS_HEADING)), /drawer__date-label/)
})

test('the sidebar shows a project\'s artifacts as the Apps carousel: a heading with its count and one row of icon tiles', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('project-1'), [
    { id: 'site', name: 'Website', builder: 'website', status: 'building' },
    { id: 'paper', name: 'Paper', builder: 'latex', status: 'error' },
    { id: 'draft', name: 'Draft', builder: 'latex', status: 'idle' },
    { id: 'notes', name: 'Notes', builder: 'latex', status: 'idle' },
  ])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, { project: { id: 'project-1', name: 'Research notes', chats: [] }, onCreateChat() {} })))
  const strip = sidebarOf(markup).slice(sidebarOf(markup).indexOf('class="drawer__apps-card project-nav__artifacts"'))
  assert.match(strip, /aria-label="Artifacts, 4\. Open all artifacts"/)
  assert.match(strip, />Artifacts<span class="icon-strip__count">4<\/span>/)
  assert.match(strip, /class="icon-strip__grid icon-strip__grid--row"/)
  assert.match(strip, /class="icon-strip__tile" aria-label="Website, Building"[^]*?drawer__apps-card-dot--building/)
  assert.match(strip, /aria-label="Paper, Build failed"[^]*?drawer__apps-card-dot--needs/)
  assert.match(strip, /aria-label="Draft, Not built"/)
  assert.match(strip, /aria-label="Notes, Not built"/)
})

test('the first build shows progress instead of requesting a nonexistent Creation', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('building-project'), [{
    id: 'game', name: 'Game', builder: 'game', preview: 'html', status: 'building', has_output: false,
  }])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, {client},
    React.createElement(ArtifactWorkspace, { projectId: 'building-project', artifactId: 'game' })))
  assert.match(markup, /Building your artifact/)
  assert.doesNotMatch(markup, /<iframe/)
  assert.match(markup, /disabled=""/)
})

test('a failed rebuild keeps the previous Creation and explains what is shown', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('failed-project'), [{
    id: 'game', name: 'Game', builder: 'game', preview: 'html', status: 'error', has_output: true,
  }])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, {client},
    React.createElement(ArtifactWorkspace, { projectId: 'failed-project', artifactId: 'game' })))
  assert.match(markup, /Showing the last successful artifact/)
  assert.doesNotMatch(markup, /Nothing built yet/)
})


test('linked app Projects open and explicitly build the real app without a duplicate Creation', () => {
  const markup = renderWorkspace({ linkedApp: { id: 123, name: 'Clock', source_dir: '/data/apps/clock' }, ...RESULTS })
  // The app leads the sidebar's results and opens the running app.
  assert.match(sidebarOf(markup), /aria-label="Clock, App"/)
  assert.match(markup, />Build &amp; update app<\/button>/)
  assert.match(markup, /Save your files first/)
  assert.match(markup, />Open app<\/span>/)
  assert.match(markup, />Artifacts<\/h2>/)
  assert.match(markup, /Open running Clock/)
  assert.doesNotMatch(markup, /draft preview/)
  assert.doesNotMatch(markup, /Editing the app’s linked source|class="project-source-notice"/)
  assert.doesNotMatch(renderWorkspace(), />Build &amp; update app<\/button>/)
})

test('managed View source advertises draft-only saves and an explicit Apply action', async () => {
  const { default: AppSourceWorkspace } = await vite.ssrLoadModule('/src/components/Projects/AppSourceWorkspace.jsx')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const app = { id: 123, name: 'Clock', source_dir: '/data/apps/clock' }
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(AppSourceWorkspace, { app, requiresApply: true })))
  assert.match(markup, />Build &amp; update app<\/button>/)
  assert.match(markup, /Saved changes require Build &amp; update app/)
})


test('ordinary preserved copies use the normal Project workspace', () => {
  const markup = renderWorkspace({ project: {
    id: 'preserved-copy', name: 'Preserved copy', chats: [], template: {},
  }, ...RESULTS })
  assert.match(markup, /aria-label="Preserved copy project"/)
  assert.match(markup, />Artifacts<\/h2>/)
  assert.match(sidebarOf(markup), /aria-label="Project settings"/)
  assert.doesNotMatch(markup, /app-source-workspace|>Build &amp; update app<\/button>/)
})

test('unavailable linked apps keep source accessible without falling back to duplicate previews', () => {
  const markup = renderWorkspace({ project: {
    id: 'missing-app', name: 'Clock', chats: [],
    template: { imported_from: { kind: 'app', id: '12', management: 'linked' } },
  }, requestedTab: OPEN_FILE })
  assert.match(markup, /linked app is unavailable/)
  assert.match(markup, /data-kind="file"[^]*?>notes.md</)
  assert.doesNotMatch(markup, />Build &amp; update app<\/button>/)
})

test('old duplicate preview links lead to the installed app rather than an inert HTML copy', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('clock'), [])
  const project = { template: {
    imported_from: { kind: 'app', management: 'linked', id: '12' },
    retired_app_previews: ['app'],
  } }
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ArtifactWorkspace, { projectId: 'clock', project, artifactId: 'app', onOpenApp() {} })))
  assert.match(markup, />Open app<\/button>/)
  assert.doesNotMatch(markup, /<iframe/)
})


test('the file tree is a list of buttons whose folder button says whether it is open', () => {
  const markup = renderFinder({}, null, [
    { name: 'drafts', path: 'drafts', type: 'directory' },
    { name: 'notes.md', path: 'notes.md', type: 'file', size: 12 },
  ])
  assert.match(markup, /class="project-tree" role="group" aria-label="Project files"/)
  // No ARIA tree it would not behave like: no arrow keys, no nested groups.
  assert.doesNotMatch(markup, /role="tree"|role="treeitem"|aria-selected/)
  assert.match(markup, /<button type="button" class="project-tree__main"[^>]*title="drafts"[^>]*aria-expanded="false"/)
  assert.doesNotMatch(markup, /title="notes.md"[^>]*aria-expanded/)
})

test('an Edit source request is handled once', async () => {
  const { readFileSync } = await import('node:fs')
  const finder = readFileSync(new URL('../../components/Projects/ProjectFinder.jsx', import.meta.url), 'utf8')
  const workspace = readFileSync(new URL('../../components/Projects/ProjectWorkspace.jsx', import.meta.url), 'utf8')
  // A remounted Finder must not replay a request: reopening a file tab the
  // person closed is the failure this guards.
  const request = finder.slice(finder.indexOf('const requestedPath ='), finder.indexOf('}, [requestedFile, source.id])'))
  assert.match(request, /if \(!requestedPath\) return[^]*?onRequestedFileHandled\?\.\(\)[^]*?openFileAt\(requestedPath\)/)
  assert.match(workspace, /onRequestedFileHandled=\{\(\) => setRequestedFile\(null\)\}/)
  // A file stops counting as loaded once another tab is in front, so Edit
  // source on it again loads it into the editor; a restored draft, already
  // edited, leaves no pending edit for a later plain load.
  const load = finder.slice(finder.indexOf('if (!selected) {\n      setFileKind'), finder.indexOf('const controller = new AbortController()'))
  assert.match(load, /if \(!selected\) \{[^]*?loadedFileRef\.current = null[^]*?return undefined/)
  assert.match(load, /if \(draft\) \{[^]*?pendingEditRef\.current = null[^]*?return undefined/)
  assert.match(workspace, /onActivate=\{\(\) => openTab\(id\)\}/)
})

test('Files shows only the project files, and the sidebar has no Project section (Share and Activity live in Settings)', () => {
  const files = renderFinder({})
  assert.doesNotMatch(files, /theme reference/i)
  const markup = renderWorkspace({ requestedTab: OPEN_FILE })
  const sidebar = sidebarOf(markup)
  assert.doesNotMatch(sidebar, /aria-label="Project"|drawer__item-text">(Share|Activity)<\/span>/)
  assert.match(sidebar, /aria-label="Project settings"/)
  assert.doesNotMatch(markup, /No uncommitted changes|Checking local changes/)
})


test('source control uses aggregate and per-file line counts, not prose status', () => {
  const markup = renderFinder({}, {
    available: true, branch: 'main', repository_scope: 'project',
    line_stats: { available: true, additions: 12, deletions: 3 },
    changes: [{ path: 'index.jsx', status: 'modified', additions: 12, deletions: 3 }],
    counts: { modified: 1 },
  })
  assert.match(markup, /12 additions and 3 deletions/)
  assert.match(markup, /project-change-diff/)
  assert.doesNotMatch(markup, /uncommitted|Saved source matches/)
})

test('a clean working tree shows zero line changes', () => {
  const markup = renderFinder({}, { available: true, branch: 'main', repository_scope: 'project', changes: [], counts: {} })
  assert.match(markup, /0 additions and 0 deletions/)
  assert.doesNotMatch(markup, /What changed\?/)
})


test('app actions live with their icon and output, GitHub and branch live with Changes', () => {
  const linkedApp = { id: 123, name: 'Clock', source_dir: '/data/apps/clock' }
  const status = { available: true, branch: 'main', repository_scope: 'project', changes: [], counts: {} }
  const sidebar = sidebarOf(renderWorkspace({ linkedApp }, status))
  assert.doesNotMatch(sidebar, /Build &amp; update|Open app|Publish|GitHub|main/)
  assert.match(sidebar, /aria-label="Project settings"/)
  assert.match(renderWorkspace({ linkedApp, ...RESULTS }, status), /project-artifacts__app-icon/)
  const markup = renderFinder({ onOpenGit() {} }, status)
  const changes = markup.slice(markup.indexOf('project-finder__changes'), markup.indexOf('project-finder__search'))
  assert.match(changes, /main/)
  assert.match(changes, /GitHub/)
})

test('main-pane diffs render old and new lines and distinguish saved content from a draft', async () => {
  const { ProjectFileDiff } = await vite.ssrLoadModule('/src/components/Projects/ProjectChangeDiff.jsx')
  const markup = renderToStaticMarkup(React.createElement(ProjectFileDiff, {
    changed: true, dirty: true,
    query: { data: { patch: 'diff --git a/note.md b/note.md\n--- a/note.md\n+++ b/note.md\n@@ -1 +1 @@\n-before\n+after\n', truncated: false } },
  }))
  assert.match(markup, /Showing saved changes/)
  assert.match(markup, /diff-view__line--del/)
  assert.match(markup, /diff-view__line--add/)
  assert.match(markup, />before<\/code>/)
  assert.match(markup, />after<\/code>/)
})

test('main-pane diff failures and binary changes have honest states', async () => {
  const { ProjectFileDiff } = await vite.ssrLoadModule('/src/components/Projects/ProjectChangeDiff.jsx')
  const render = props => renderToStaticMarkup(React.createElement(ProjectFileDiff, props))
  assert.match(render({ query: {}, changed: false }), /No saved changes against HEAD/)
  assert.match(render({ query: { isError: true }, changed: true }), /Retry diff/)
  assert.match(render({ query: { data: { binary: true } }, changed: true }), /Binary file changed/)
})

test('a shared repository of new files explains the summary while retaining expanded counts', () => {
  const markup = renderFinder({}, {
    available: true, repository_scope: 'shared', branch: 'main', truncated: false,
    line_stats: { available: true, additions: 121, deletions: 0 },
    changes: [{ path: 'index.html', status: 'untracked', additions: 121, deletions: 0 }],
    counts: { untracked: 1 },
  })
  const changes = markup.slice(markup.indexOf('project-finder__changes'), markup.indexOf('project-finder__search'))
  const summary = changes.slice(0, changes.indexOf('</summary>'))
  assert.match(summary, /> New files<|>New files</)
  assert.match(summary, />1 file</)
  assert.doesNotMatch(summary, /121 additions/)
  assert.doesNotMatch(changes, /History is off|Turn on|>main</)
  assert.match(changes, /View changes in index.html, added[^]*121 additions and 0 deletions/)
})

test('tracked changes and project-owned repositories retain their ordinary line summary', () => {
  for (const status of [
    { repository_scope: 'shared', counts: { untracked: 1, modified: 1 } },
    { repository_scope: 'project', counts: { untracked: 1 } },
    { repository_scope: 'shared', counts: { untracked: 1 }, truncated: true },
  ]) {
    const markup = renderFinder({}, {
      available: true, changes: [], line_stats: { available: true, additions: 121, deletions: 2 }, ...status,
    })
    const summary = markup.slice(markup.indexOf('project-finder__changes'), markup.indexOf('</summary>', markup.indexOf('project-finder__changes')))
    assert.match(summary, /Changes/)
    assert.match(summary, /121 additions and 2 deletions/)
    assert.doesNotMatch(summary, /New files/)
  }
})


test('Files names its changed files, which open Changes one level further in', () => {
  const status = {
    available: true, branch: 'main', repository_scope: 'project',
    changes: [{ path: 'a.md', status: 'modified', additions: 1, deletions: 0 }, { path: 'b.md', status: 'untracked', additions: 2, deletions: 0 }],
    counts: { modified: 1, untracked: 1 },
  }
  const markup = renderWorkspace({ requestedTab: OPEN_FILE }, status)
  assert.match(sidebarOf(markup), /drawer__item-text">Files<\/span><span class="drawer__item-count">2 changed</)
  const inside = markup.slice(markup.indexOf('project-nav__level--in'))
  assert.match(inside, /drawer__item-text">Changes<\/span><span class="drawer__item-count">2</)
})

test('a conflicted file says so in its row, not only to a screen reader', () => {
  const status = { available: true, branch: 'main', repository_scope: 'project', head: 'abc', changes: [{ path: 'docs/a.md', status: 'conflict' }], counts: { conflict: 1 } }
  assert.match(renderFinder({}, status), />a\.md<\/span><\/span><span class="project-change-diff__conflict">Conflict</)
})

test('the Changes list gives each file its folder, counts and Discard, and Discard all past one', () => {
  const status = {
    available: true, branch: 'main', repository_scope: 'project', head: 'abc',
    line_stats: { available: true, additions: 3, deletions: 1 },
    changes: [
      { path: 'a.md', status: 'modified', additions: 1, deletions: 1 },
      { path: 'notes/new.md', status: 'untracked', additions: 2, deletions: 0 },
    ],
    counts: { modified: 1, untracked: 1 },
  }
  const changes = renderFinder({}, status)
  assert.match(changes, /aria-label="View changes in a.md, modified"/)
  // Its folder is a row of its own above it, as in Files.
  assert.match(changes, /aria-expanded="true"[^]*?project-tree__name">notes<\/span>[^]*?aria-label="View changes in notes\/new.md, added"[^]*?>new.md</)
  assert.match(changes, /aria-label="Discard changes to a.md"/)
  assert.match(changes, />Discard all changes</)
  assert.match(changes, /placeholder="What changed\?"[^]*>Commit</)
  // Viewers who may not change the files see no Discard.
  const readOnly = renderFinder({ fileSource: {
    id: 'viewer', readOnly: true,
    filesKey: path => ['projects', 'files', 'viewer', path], gitStatusKey: () => ['projects', 'git', 'project-1', 'status'], gitDiffKey: path => ['d', path],
    files: async () => new Response('{"entries":[]}'), gitStatus: async () => new Response('{}'), gitDiff: async () => new Response('{}'), readFile: async () => new Response('{}'),
  } }, status)
  assert.doesNotMatch(readOnly, /Discard/)
  // A project inside a shared repository has no Discard: it always refuses
  // until the project starts its own versioning.
  const shared = renderFinder({}, { ...status, repository_scope: 'shared' })
  assert.match(shared, /aria-label="View changes in a.md, modified"/)
  assert.doesNotMatch(shared, /Discard/)
})

test('Discard sends the rows the owner was shown, never a request for every change', async () => {
  const { readFileSync } = await import('node:fs')
  const finder = readFileSync(new URL('../../components/Projects/ProjectFinder.jsx', import.meta.url), 'utf8')
  const client = readFileSync(new URL('../../api/client.js', import.meta.url), 'utf8')
  assert.match(finder, /onClick=\{\(\) => discardChanges\(gitChanges\.map\(change => change\.path\)\)\}>Discard all changes/)
  assert.doesNotMatch(finder, /discardChanges\(null\)/)
  assert.doesNotMatch(client, /discardChanges: \(projectId, paths = null\)/)
  // A discard that landed but left Git's index staged says so, and a failed
  // one still refreshes the list, since files may have changed.
  const discard = finder.slice(finder.indexOf('const discardChanges ='), finder.indexOf('async function saveFile('))
  assert.match(discard, /if \(result\?\.staging_error\) setDiscardError\(result\.staging_error\)/)
  assert.match(discard, /catch \(cause\) \{[^]*?await refetchWorkspace\(\)\.catch/)
})

test('side-by-side diff lines wrap instead of being cut off', async () => {
  const { readFileSync } = await import('node:fs')
  const css = readFileSync(new URL('../../components/Projects/Projects.css', import.meta.url), 'utf8')
  const text = css.match(/\.project-split-diff__text \{([^}]*)\}/)[1]
  assert.match(text, /white-space: pre-wrap/)
  assert.match(text, /overflow-wrap: anywhere/)
  assert.doesNotMatch(text, /text-overflow|overflow: hidden|white-space: pre;/)
})

test('saved changes read side by side, the last commit beside the file now', async () => {
  const { ProjectFileDiff } = await vite.ssrLoadModule('/src/components/Projects/ProjectChangeDiff.jsx')
  const markup = renderToStaticMarkup(React.createElement(ProjectFileDiff, {
    changed: true, layout: 'split',
    query: { data: { patch: 'diff --git a/note.md b/note.md\n--- a/note.md\n+++ b/note.md\n@@ -1 +1 @@\n-before line\n+after line\n', truncated: false } },
  }))
  assert.match(markup, /aria-label="Side-by-side diff for note.md"/)
  assert.match(markup, /<span>Last commit<\/span><span>Now<\/span>/)
  assert.match(markup, /project-split-diff--del"><mark>before<\/mark> line/)
  assert.match(markup, /project-split-diff--add"><mark>after<\/mark> line/)
})

// ── A remote project: the ordinary screen, within the member's role ─────────
const { guestChatsKey } = await vite.ssrLoadModule('/src/lib/projectGuestChats.js')
const { memberFileSource } = await vite.ssrLoadModule('/src/lib/projectMembership.js')

function renderMemberWorkspace(role, { chats = [], status, props = {} } = {}) {
  const projectId = 'remote-invite-1'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(guestChatsKey(projectId), chats)
  if (status) client.setQueryData(['projects', 'git', projectId, 'status'], status)
  return renderToStaticMarkup(
    React.createElement(
      QueryClientProvider,
      { client },
      React.createElement(ProjectWorkspace, {
        project: {
          id: projectId, name: 'Garden', project_type: 'blank',
          template: { actions: [{ id: 'plan', name: 'Plan beds', prompt: 'Plan' }] },
        },
        membership: { role, ownerName: '@ana', members: [] },
        ...props,
        onCreateChat() {},
        onOpenArtifact() {},
        onOpenChat() {},
      }),
    ),
  )
}

// The file tree lives in the sidebar while Files is stepped in, so a
// member's file actions are read from the Finder itself.
function renderMemberFinder(role) {
  return renderFinder({
    fileSource: memberFileSource('project-1', role),
  })
}

test('a remote project opens in the ordinary project workspace, without its owner’s own controls', () => {
  const markup = renderMemberWorkspace('editor', {
    chats: [
      { id: 'c1', title: 'Beds', mine: true, shared: false, author: 'Sam' },
      { id: 'c2', title: 'Paths', mine: false, shared: true, author: 'Ana' },
    ],
    status: { available: true, branch: 'main', repository_scope: 'project', changes: [], counts: {} },
    props: { requestedTab: OPEN_FILE },
  })
  const sidebar = sidebarOf(markup)
  // The same workspace as any project: its sidebar, Files, and Settings (Knowledge and People).
  assert.match(sidebar, /drawer__item-text">Files<\/span>/)
  assert.match(sidebar, /aria-label="Project settings"/)
  // Its name alone, as the owner's sidebar reads: no owner or role under it.
  assert.match(sidebar, /<strong>Garden<\/strong>/)
  assert.doesNotMatch(sidebar, /’s project|· Member/)
  // Renaming, sharing and the GitHub connection are the owner's.
  assert.doesNotMatch(markup, /aria-label="Rename Garden"/)
  assert.doesNotMatch(sidebar, /drawer__item-text">Share</)
  assert.doesNotMatch(markup, />GitHub</)
  // Its Chats are the member's own and those shared with the project.
  assert.match(sidebar, /drawer__item-text">New chat<\/span>/)
  // My chats / Shared chats, as the Möbius sidebar's Recents / Archived: My
  // chats shows first, with the member's own; others' wait under Shared chats.
  assert.match(sidebar, /role="tablist" aria-label="Chat lists"[^]*aria-selected="true"[^>]*>[^]*?My chats<\/span><\/button>[^]*aria-selected="false"[^>]*>[^]*?Shared chats<\/span><\/button>/)
  assert.match(sidebar, /role="tabpanel"[^]*Beds<\/span><\/button>/)
  assert.doesNotMatch(sidebar, /Paths/)
  assert.doesNotMatch(markup, /Plan beds/)
  // An editor adds files (New file, New folder, Upload).
  const files = renderMemberFinder('editor')
  assert.match(files, /aria-label="Add to Files"/)
})

test('Files says when a shared project has more files than Möbius follows', () => {
  const membership = { role: 'editor', ownerName: '@ana', members: [] }
  const files = extra => renderMemberWorkspace('editor', { props: { requestedTab: OPEN_FILE, membership: { ...membership, ...extra } } })
  assert.match(files({ fileCap: 2000 }), /role="status">This project has more than 2,000 files, [^<]*may not reach everyone\./)
  assert.doesNotMatch(files({ fileCap: null }), /may not reach everyone/)
})

test('a viewer of a remote project reads it but neither writes nor starts chats', () => {
  const markup = renderMemberWorkspace('viewer', { props: { requestedTab: OPEN_FILE } })
  assert.doesNotMatch(markup, /· Member/)
  assert.doesNotMatch(markup, /New chat|Start a chat/)
  const files = renderMemberFinder('viewer')
  assert.doesNotMatch(files, /aria-label="Add to Files"/)
  assert.match(markup, /You can read the chats others share with the project\./)
})

test('a remote project’s chat opens bare in its tab; Share and Delete live in its sidebar row’s menu', async () => {
  const { RemoteProjectChat } = await vite.ssrLoadModule('/src/components/Projects/RemoteProject.jsx')
  const { projectCollaborationKey } = await vite.ssrLoadModule('/src/lib/projectMembership.js')
  const projectId = 'remote-invite-1'
  const render = chatId => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    client.setQueryData(guestChatsKey(projectId), [
      { id: 'c1', title: 'Beds', mine: true, shared: false, author: 'Sam' },
      { id: 'c2', title: 'Paths', mine: false, shared: true, author: 'Ana' },
    ])
    client.setQueryData(projectCollaborationKey(projectId), { role: 'editor', members: [] })
    return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
      React.createElement(RemoteProjectChat, { projectId, chatId, onOpenProject() {}, onClose() {} })))
  }
  const mine = render('c1')
  // A shell tab of its own keeps Back and the title, never the actions.
  assert.match(mine, /<h2>Beds<\/h2>/)
  assert.doesNotMatch(mine, /Share with the project|>Delete</)
  assert.match(mine, /class="project-share__chat-frame"/)
  const theirs = render('c2')
  assert.match(theirs, /<h2>Paths<\/h2>/)
  assert.match(render('gone'), /This chat is no longer shared with you\./)
})

// Build & update app commits what it publishes, so uncommitted source is saved
// work the running app lacks. The offer must not depend on this view having
// watched the typing: a reload, a closed pane or a background draft save
// would otherwise strand it unpublished with no way to publish it.
test('an app\'s View source offers Build & update app whenever saved source is not yet published', async () => {
  const { default: AppSourceWorkspace } = await vite.ssrLoadModule('/src/components/Projects/AppSourceWorkspace.jsx')
  const { appSourceQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
  const app = { id: 124, name: 'Timer', source_dir: '/data/apps/timer' }
  const view = status => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    client.setQueryData(appSourceQueries.keys.gitStatus(app.id), status)
    return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
      React.createElement(AppSourceWorkspace, { app })))
  }
  const unpublished = view({ available: true, counts: { modified: 1 }, changes: [{ path: 'index.jsx', status: 'modified' }] })
  assert.match(unpublished, />Build &amp; update app<\/button>/)
  assert.match(unpublished, /Saved changes require Build &amp; update app/)
  const published = view({ available: true, counts: {}, changes: [] })
  assert.doesNotMatch(published, />Build &amp; update app<\/button>|class="project-source-notice"/)
})

test('the project has one search, in its header', () => {
  const markup = renderWorkspace({ requestedTab: OPEN_FILE })
  const header = markup.slice(markup.indexOf('project-nav__header'), markup.indexOf('project-nav__track'))
  assert.match(header, /aria-label="Search file names and text \(Ctrl\+P\)"/)
  assert.equal(markup.match(/Search file names and text \(Ctrl\+P\)" title/g).length, 1)
  assert.doesNotMatch(markup, /Filter files/)
  assert.doesNotMatch(markup, /role="dialog" aria-label="Search this project"/)
})

test('the owner files an existing chat under the project from its Chats heading', () => {
  const sidebar = sidebarOf(renderWorkspace())
  assert.match(sidebar, /class="project-nav__chats-head"><h2 class="drawer__label drawer__label--section">[^]*?<span>Chats<\/span><\/h2><button type="button" class="project-nav__chats-add" aria-label="Add an existing chat"/)
})

test('Shared chats appear once a project is shared, and its people stay in Settings alone', () => {
  const alone = sidebarOf(renderWorkspace())
  assert.doesNotMatch(alone, /Shared chats|role="tab/)
  const shared = sidebarOf(renderWorkspace({}, undefined, { shared: true }))
  assert.match(shared, /My chats<\/span><\/button>[^]*?Shared chats<\/span><\/button>[^]*?<\/div><button type="button" class="project-nav__chats-add"/)
  assert.match(shared, /role="tabpanel" aria-labelledby="project-chats-project-1-tab-mine"/)
  assert.doesNotMatch(shared, /see its people/)
  assert.match(shared, /aria-label="Project settings"/)
})

// A project whose blank chat is in front, its greeting drawn as the chat
// view draws it (ChatView's empty state renders ChatLandingGreeting).
function renderLanding({ template, artifacts = [], draft = '' } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('project-1'), artifacts)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, {
      project: { id: 'project-1', name: 'Research notes', project_type: 'blank', chats: [], template },
      requestedTab: { tab: 'chat:blank', key: 1 },
      renderChat: () => React.createElement(ChatLandingGreeting, { onSuggestion() {}, draft }),
      onCreateChat() {},
      onOpenChat() {},
    })))
}

const pageOf = markup => markup.slice(markup.indexOf('project-tabs__body'))

test("a project's new chat names the project under its own mark, in place of the Möbius mark", () => {
  const page = pageOf(renderLanding())
  assert.match(page, /class="project-identity-icon[^"]*"[^]*?<p class="chat__empty-place">Research notes<\/p><p class="chat__empty-title">What&#x27;s on your mind\?<\/p>/)
  assert.doesNotMatch(page, /moebius\.png/)
  // A blank project has no starters and no results: nothing else to offer.
  assert.doesNotMatch(page, /chat__empty-suggestions|chat__empty-action/)
})

test("a project's new chat offers its template's starter prompts and keeps its main result one tap away", () => {
  const page = pageOf(renderLanding({
    template: {
      previews: [{ id: 'document' }],
      actions: [{ id: 'outline', name: 'Outline a chapter', prompt: 'Outline chapter one.' }],
    },
    artifacts: [
      { id: 'notes', name: 'Notes', source: 'notes.md' },
      { id: 'document', name: 'PDF', source: 'main.tex', has_output: false },
    ],
  }))
  assert.match(page, /<button type="button" class="chat__empty-action">Open PDF<\/button>/)
  // Each starter is a real button (no role overriding it) in a labelled group.
  assert.match(page, /<div class="chat__empty-suggestions" role="group" aria-label="Suggestions"><button type="button" class="chat__quick-action-chip"><span class="chat__empty-suggestion-label">Outline a chapter<\/span><\/button><\/div>/)
  // The landing is the chat: the result and its source stay closed until asked for.
  assert.doesNotMatch(page, /project-finder|artifact-workspace/)
})

test("a project's greeting reaches its chats only inside the project, and a member gets no owner starters", () => {
  // Outside a project the greeting is the Möbius one.
  const plain = renderToStaticMarkup(React.createElement(ChatLandingGreeting, { onSuggestion() {} }))
  assert.match(plain, /<img class="chat__empty-glyph" src="\/moebius\.png"[^>]*\/><p class="chat__empty-title">What&#x27;s on your mind\?<\/p>$/)
  // Before the project's chat arrives, the waiting state already names it.
  assert.match(pageOf(renderWorkspace()), /chat__empty-place">Research notes</)
  const member = renderMemberWorkspace('editor')
  assert.match(pageOf(member), /chat__empty-place">Garden</)
  assert.doesNotMatch(member, /chat__empty-suggestions/)
})

test("a starter prompt is offered only into an empty composer, never over a typed or restored draft", () => {
  const template = { actions: [{ id: 'outline', name: 'Outline a chapter', prompt: 'Outline chapter one.' }] }
  // ChatView hands the greeting its composer text, which is also where a
  // draft saved for this chat comes back: either way the chips are withheld.
  assert.match(pageOf(renderLanding({ template, draft: '   ' })), /chat__empty-suggestions/)
  const drafted = pageOf(renderLanding({ template, draft: 'Half a thought' }))
  assert.doesNotMatch(drafted, /chat__empty-suggestions|Outline a chapter/)
  assert.match(drafted, /chat__empty-place">Research notes</)
})
