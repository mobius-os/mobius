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

after(() => vite.close())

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

test('Results, Chats, and Files form one ordered project workspace without tabs', () => {
  const markup = renderWorkspace()
  assert.doesNotMatch(markup, /role="tablist"|role="tab"|role="tabpanel"/)
  assert.match(markup, /aria-label="Project overview"/)
  const artifacts = markup.indexOf('>Results</h2>')
  const chats = markup.indexOf('>Chats</h2>')
  const files = markup.indexOf('aria-label="Folder location"')
  assert.ok(artifacts >= 0 && artifacts < chats)
  assert.ok(chats < files)
})

test('the file explorer owns filtering and creation while the workspace has no redundant action header', () => {
  const markup = renderWorkspace()
  assert.match(markup, /class="project-finder__explorer"/)
  assert.match(markup, /aria-label="Research notes workspace"/)
  assert.match(markup, /role="toolbar" aria-label="File actions"/)
  for (const label of ['New file', 'New folder', 'Upload']) {
    assert.match(markup, new RegExp(`aria-label="${label}"`))
  }
  assert.match(markup, /placeholder="Filter files"/)
  assert.match(markup, /aria-label="New chat"/)
  assert.doesNotMatch(markup, /project-workspace__header/)
  assert.doesNotMatch(markup, /Actions for Research notes/)
  assert.doesNotMatch(markup, /project-build-button/)
})


test('project chat rows stay plain rows whose actions open only on request', () => {
  const markup = renderWorkspace({
    project: {
      id: 'project-chats',
      name: 'Research notes',
      chats: [
        { id: 'used', title: 'Plan', has_messages: true },
        { id: 'blank', title: '', has_messages: false },
        { id: 'filed', title: 'Old', has_messages: true, archived_at: '2026-10-01T00:00:00Z' },
        { id: 'live', title: '', has_messages: false },
      ],
    },
    liveChatById: new Map([['live', { id: 'live', title: 'Draft outline', has_messages: true, running: true }]]),
    pinnedChatIds: new Set(),
    chatActions: { onPin() {}, onSetArchived() {}, onRename() {}, onDelete() {} },
  })
  assert.equal((markup.match(/class="project-chats__row"/g) || []).length, 4)
  assert.match(markup, /<strong>New chat<\/strong><small>Empty<\/small>/)
  assert.match(markup, /<strong>Old<\/strong><small>Archived<\/small>/)
  assert.match(markup, /<strong>Draft outline<\/strong><small class="project-chats__status--working">Working…<\/small>/)
  assert.doesNotMatch(markup, /role="menu"/)
})

test('the first build shows progress instead of requesting a nonexistent Creation', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('building-project'), [{
    id: 'game', name: 'Game', builder: 'game', preview: 'html', status: 'building', has_output: false,
  }])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, {client},
    React.createElement(ArtifactWorkspace, { projectId: 'building-project', artifactId: 'game' })))
  assert.match(markup, /Building your Result/)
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
  assert.match(markup, /Showing the last successful Result/)
  assert.doesNotMatch(markup, /Nothing built yet/)
})


test('linked app Projects open and explicitly build the real app without a duplicate Creation', () => {
  const markup = renderWorkspace({ linkedApp: { id: 123, name: 'Clock', source_dir: '/data/apps/clock' } })
  assert.match(markup, />Build &amp; update app<\/button>/)
  assert.match(markup, /Save your files first/)
  assert.match(markup, />Open app<\/span>/)
  assert.match(markup, />Results<\/h2>/)
  assert.match(markup, /Open running Clock/)
  assert.doesNotMatch(markup, /draft preview/)
  assert.match(markup, /Möbius theme reference/)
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
  } })
  assert.match(markup, /aria-label="Preserved copy project"/)
  assert.match(markup, /aria-label="Project overview"/)
  assert.match(markup, />Results<\/h2>/)
  assert.match(markup, />(Collaborate|Share)<\/span>/)
  assert.doesNotMatch(markup, /app-source-workspace|>Build &amp; update app<\/button>/)
})

test('unavailable linked apps keep source accessible without falling back to duplicate previews', () => {
  const markup = renderWorkspace({ project: {
    id: 'missing-app', name: 'Clock', chats: [],
    template: { imported_from: { kind: 'app', id: '12', management: 'linked' } },
  } })
  assert.match(markup, /linked app is unavailable/)
  assert.match(markup, /aria-label="File actions"/)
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


test('theme belongs beside Files, and collaboration and activity remain distinct actions', () => {
  const markup = renderWorkspace()
  assert.ok(markup.indexOf('Möbius theme reference') > markup.indexOf('aria-label="Folder location"'))
  assert.match(markup, /aria-label="(?:Collaborate|Share project)"/)
  assert.match(markup, /aria-label="Project activity"/)
  assert.doesNotMatch(markup, /No uncommitted changes|Checking local changes/)
})


test('a live copy shows its sync with the sharer instead of Share', () => {
  const markup = renderWorkspace({}, undefined, { template: { live_copy: { from_handle: 'ana' } } })
  assert.match(markup, /Syncing with @ana/)
  assert.doesNotMatch(markup, /aria-label="Share project"/)
  assert.match(markup, /aria-label="Project activity"/)
})


test('source control uses aggregate and per-file line counts, not prose status', () => {
  const markup = renderWorkspace({}, {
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
  const markup = renderWorkspace({}, { available: true, branch: 'main', repository_scope: 'project', changes: [], counts: {} })
  assert.match(markup, /0 additions and 0 deletions/)
  assert.doesNotMatch(markup, /Commit changes/)
})


test('app actions live with their icon and output, GitHub and branch live with Changes', () => {
  const markup = renderWorkspace({ linkedApp: { id: 123, name: 'Clock', source_dir: '/data/apps/clock' } }, {
    available: true, branch: 'main', repository_scope: 'project', changes: [], counts: {},
  })
  const header = markup.slice(markup.indexOf('project-workspace__bar'), markup.indexOf('project-workspace__view'))
  assert.doesNotMatch(header, /Build &amp; update|Open app|Publish|GitHub|main/)
  assert.match(header, /Collaborate|Share/)
  assert.match(header, /Activity/)
  assert.match(markup, /project-artifacts__app-icon/)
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

test('a shared repository of new files explains the summary while retaining expanded counts and versioning', () => {
  const markup = renderWorkspace({}, {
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
  assert.match(changes, /Start versioning/)
  assert.match(changes, /121 additions and 0 deletions/)
  assert.match(changes, /View changes in index.html/)
})

test('tracked changes and project-owned repositories retain their ordinary line summary', () => {
  for (const status of [
    { repository_scope: 'shared', counts: { untracked: 1, modified: 1 } },
    { repository_scope: 'project', counts: { untracked: 1 } },
    { repository_scope: 'shared', counts: { untracked: 1 }, truncated: true },
  ]) {
    const markup = renderWorkspace({}, {
      available: true, changes: [], line_stats: { available: true, additions: 121, deletions: 2 }, ...status,
    })
    const summary = markup.slice(markup.indexOf('project-finder__changes'), markup.indexOf('</summary>', markup.indexOf('project-finder__changes')))
    assert.match(summary, /Changes/)
    assert.match(summary, /121 additions and 2 deletions/)
    assert.doesNotMatch(summary, /New files/)
  }
})

// ── A remote project: the ordinary screen, within the member's role ─────────
const { guestChatsKey } = await vite.ssrLoadModule('/src/lib/projectGuestChats.js')

function renderMemberWorkspace(role, { chats = [], status } = {}) {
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
        membership: { role, ownerHandle: 'ana', members: [] },
        onCreateChat() {},
        onOpenArtifact() {},
        onOpenChat() {},
      }),
    ),
  )
}

test('a remote project opens in the ordinary project screen, without its owner’s own controls', () => {
  const markup = renderMemberWorkspace('editor', {
    chats: [
      { id: 'c1', title: 'Beds', mine: true, shared: false, author: 'Sam' },
      { id: 'c2', title: 'Paths', mine: false, shared: true, author: 'Ana' },
    ],
    status: { available: true, branch: 'main', repository_scope: 'project', changes: [], counts: {} },
  })
  // The same screen as any project: Results, Chats, Files, theme, Activity.
  assert.match(markup, /aria-label="Project overview"/)
  assert.ok(markup.indexOf('>Results</h2>') < markup.indexOf('>Chats</h2>'))
  assert.match(markup, /Möbius theme reference/)
  assert.match(markup, /aria-label="Project activity"/)
  assert.match(markup, /@ana’s project · Editor/)
  // Renaming, sharing and the GitHub connection are the owner's.
  assert.doesNotMatch(markup, /aria-label="Rename Garden"/)
  assert.doesNotMatch(markup, /aria-label="Share project"/)
  assert.doesNotMatch(markup, />GitHub</)
  // Its Chats are the member's own and those shared with the project.
  assert.match(markup, /aria-label="New chat"/)
  assert.match(markup, /Beds<\/strong><small>You · only you see it/)
  assert.match(markup, /Paths<\/strong><small>Ana · shared with the project/)
  assert.doesNotMatch(markup, /Plan beds/)
  // An editor writes the files.
  for (const label of ['New file', 'New folder', 'Upload']) {
    assert.match(markup, new RegExp(`aria-label="${label}"`))
  }
})

test('a viewer of a remote project reads it but neither writes nor starts chats', () => {
  const markup = renderMemberWorkspace('viewer')
  assert.match(markup, /@ana’s project · Viewer/)
  assert.doesNotMatch(markup, /aria-label="New chat"/)
  for (const label of ['New file', 'New folder', 'Upload']) {
    assert.doesNotMatch(markup, new RegExp(`aria-label="${label}"`))
  }
  assert.match(markup, /Chats others share with the project appear here\./)
})

test('a remote project’s chat opens in its own tab, with its author’s Share and Delete', async () => {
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
  assert.match(mine, /<h2>Beds<\/h2>/)
  assert.match(mine, />Share with the project</)
  assert.match(mine, />Delete</)
  assert.match(mine, /class="project-share__chat-frame"/)
  // Someone else's shared chat: read, never shared or deleted by this member.
  const theirs = render('c2')
  assert.match(theirs, /<h2>Paths<\/h2>/)
  assert.doesNotMatch(theirs, />Delete</)
  assert.match(render('gone'), /This chat is no longer shared with you\./)
})
