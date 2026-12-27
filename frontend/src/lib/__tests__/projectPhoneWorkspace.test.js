/* A project on a phone (narrower than its compact width) has no tab strip:
   its drawer lists what is open, each with Close, and a closed result stops
   running. Mounted with react-dom so the drawer and its rows really change. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React, { act } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { click, h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { shellHistory } from './dismissibleHistoryModel.mjs'

// The workspace measures itself; every fake element is 0 px wide, so it is a phone.
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
// Nothing here needs the server; requests simply never answer.
globalThis.fetch = () => new Promise(() => {})
// Files, once restored, mounts the finder, which keeps timers on `window`.
for (const name of ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout']) window[name] ||= globalThis[name].bind(globalThis)
const windowListeners = new Map()
window.addEventListener = (type, listener) => {
  if (!windowListeners.has(type)) windowListeners.set(type, new Set())
  windowListeners.get(type).add(listener)
}
window.removeEventListener = (type, listener) => windowListeners.get(type)?.delete(listener)
// The first paint is measured as wide (its tab strip reads `dataset`).
Object.defineProperty(document.createElement('div').constructor.prototype, 'dataset', {
  get() { this._dataset ||= {}; return this._dataset },
})
function keyOnWindow(event) {
  act(() => { for (const listener of [...(windowListeners.get('keydown') || [])]) listener(event) })
}

const vite = await createSsrRenderServer()
const { default: ProjectWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ProjectWorkspace.jsx')
const { projectQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { HistoryDismissProvider } = await vite.ssrLoadModule('/src/hooks/useHistoryDismiss.jsx')
const { settleTabRequest } = await vite.ssrLoadModule('/src/lib/projectOpenTabs.js')
afterEach(unmountAll)
after(() => vite.close())

const PROJECT = { id: 'project-1', name: 'Research notes', project_type: 'blank', chats: [] }

function openOnPhone(requestedTab) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [
    { id: 'site', name: 'Site', builder: 'website', status: 'built' },
  ])
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  return mount(h(ProjectWorkspace, {
    project: PROJECT,
    inFront: true,
    requestedTab,
    renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
    onBack() {},
  }), { wrap: node => h(QueryClientProvider, { client }, node) })
}

// An artifact's icon in the sidebar.
const artifactTile = (container, name) => container.querySelectorAll('.icon-strip__tile').find(tile => tile.getAttribute('aria-label').startsWith(name)) || null
// The line under the project's name in the phone's bar: what is in front.
const inFrontTitle = container => container.querySelector('.project-workspace__bar').querySelector('.project-nav__in-front')?.textContent || ''

function button(container, label) {
  return container.querySelectorAll('button').find(node => node.getAttribute('aria-label') === label) || null
}

// The bar's one button on the left: Back, one step at a time.
const barBack = container => container.querySelector('.project-workspace__bar').querySelector('.project-nav__home')

test('a phone’s bar has one button on its left, which steps back from what is open to the project’s list, then out', () => {
  let left = 0
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [{ id: 'site', name: 'Site', builder: 'website', status: 'built' }])
  const { container } = mount(h(ProjectWorkspace, {
    project: PROJECT, inFront: true, requestedTab: { tab: 'artifact:site', key: 1 }, renderChat: () => null, onBack: () => { left += 1 },
  }), { wrap: node => h(QueryClientProvider, { client }, node) })
  const bar = container.querySelector('.project-workspace__bar')
  const label = () => barBack(container).getAttribute('aria-label')
  assert.equal(bar.querySelectorAll('button').length, 2, 'Back and search, no menu beside them')
  assert.equal(bar.querySelector('.project-nav__title').textContent, PROJECT.name)
  assert.equal(inFrontTitle(container), 'Site')
  assert.equal(label(), `Back to ${PROJECT.name}`)
  click(barBack(container))
  assert.ok(drawerShown(container), 'the project’s own list')
  assert.equal(inFrontTitle(container), '', 'which nothing is in front of')
  click(container.querySelectorAll('.project-nav__row').find(row => row.textContent === 'Files'))
  assert.match(container.querySelector('.project-nav').className, /is-in/)
  assert.ok(!container.querySelector('.project-nav__back'), 'Files has no second way back')
  assert.equal(label(), `Back to ${PROJECT.name}`)
  click(barBack(container))
  assert.doesNotMatch(container.querySelector('.project-nav').className, /is-in/)
  assert.equal(left, 0)
  assert.equal(label(), 'All projects')
  click(barBack(container))
  assert.equal(left, 1)
})

test('a phone shows one item at a time, with no tabs and no list of open ones', () => {
  const { container } = openOnPhone({ tab: 'artifact:site', key: 1 })
  assert.equal(container.querySelector('.project-tabs__strip'), null)
  assert.equal(container.querySelectorAll('.project-tabs__panel').length, 1, 'the result is open')
  assert.equal(inFrontTitle(container), 'Site')
  assert.ok(!button(container, 'Close Site'))
})

test('a phone’s list stops the artifact it opens over, which is back in front when chosen again', () => {
  const { container } = openOnPhone({ tab: 'artifact:site', key: 1 })
  const running = () => container.querySelectorAll('.artifact-workspace').length
  assert.equal(running(), 1)
  click(barBack(container))
  assert.ok(drawerShown(container))
  assert.equal(running(), 0)
  click(artifactTile(container, 'Site'))
  assert.equal(running(), 1)
  assert.equal(inFrontTitle(container), 'Site')
})

test('a reload reopens what the project had open instead of starting a new chat', () => {
  const saved = new Map([['mobius:project-open:project-1', JSON.stringify({ tabs: ['results', 'artifact:site', 'chat:8', 'chat:7'], activeTab: 'chat:7', files: null })]])
  globalThis.sessionStorage = {
    getItem: key => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key),
  }
  try {
    let started = 0
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    client.setQueryData(projectQueries.keys.chats(PROJECT.id), [{ id: 7, title: 'Plan the launch', has_messages: true }, { id: 8, title: 'Notes', has_messages: true }])
    client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [{ id: 'site', name: 'Site', builder: 'website', status: 'built' }])
    const { container } = mount(h(ProjectWorkspace, {
      project: PROJECT,
      inFront: true,
      onStartChat: () => { started += 1 },
      chatActions: {},
      renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
    }), { wrap: node => h(QueryClientProvider, { client }, node) })
    assert.equal(inFrontTitle(container), 'Plan the launch')
    assert.deepEqual(container.querySelectorAll('.test-chat').map(node => node.textContent), ['7'], 'only the chat in front loads')
    assert.equal(started, 0)
    const panels = () => container.querySelectorAll('.project-tabs__panel').length
    assert.equal(panels(), 1, 'a restored result behind the chat does not start running')
    click(artifactTile(container, 'Site'))
    assert.equal(panels(), 2, 'it starts when shown')
  } finally {
    delete globalThis.sessionStorage
  }
})

test('a phone keeps one artifact running, not every one that was opened', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), ['Site', 'Paper'].map(name => ({ id: name.toLowerCase(), name, builder: 'website', status: 'built' })))
  const { container } = mount(h(ProjectWorkspace, {
    project: PROJECT, inFront: true, visible: true, requestedTab: { tab: 'artifact:site', key: 1 }, renderChat: () => null,
  }), { wrap: node => h(QueryClientProvider, { client }, node) })
  const panels = () => container.querySelectorAll('.project-tabs__panel').length
  assert.equal(panels(), 1)
  click(artifactTile(container, 'Paper'))
  assert.equal(inFrontTitle(container), 'Paper')
  assert.equal(panels(), 1, 'the one before it stopped')
})

test('a reload brings the sidebar back at Changes', () => {
  const saved = new Map([['mobius:project-open:project-1', JSON.stringify({ tabs: ['chat:7'], activeTab: 'chat:7', files: 'changes' })]])
  globalThis.sessionStorage = {
    getItem: key => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key),
  }
  try {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    client.setQueryData(projectQueries.keys.chats(PROJECT.id), [{ id: 7, title: 'Plan the launch', has_messages: true }])
    client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [])
    const { container } = mount(h(ProjectWorkspace, {
      project: PROJECT,
      inFront: true,
      chatActions: {},
      renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
    }), { wrap: node => h(QueryClientProvider, { client }, node) })
    assert.match(container.querySelector('.project-nav').className, /is-in/, 'the sidebar is stepped into Files')
    assert.match(container.querySelector('.project-nav__subtitle')?.textContent || '', /^Changes/)
    assert.equal(JSON.parse(saved.get('mobius:project-open:project-1')).files, 'changes', 'and keeps that for the next reload')
  } finally {
    delete globalThis.sessionStorage
  }
})

test('Settings opens as a page in front of a phone’s drawer; Back leaves its page, then returns to the drawer', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [])
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  const history = shellHistory()
  const { container } = mount(h(ProjectWorkspace, { project: PROJECT, inFront: true, requestedTab: { tab: 'results', key: 1 }, onBack() {} }), {
    wrap: node => historyWrap(history)(h(QueryClientProvider, { client }, node)),
  })
  const drawer = () => /is-open/.test(container.querySelector('.project-nav-overlay').className)
  const title = () => container.querySelector('h1')?.textContent
  click(barBack(container))
  click(button(container, 'Project settings'))
  assert.equal(drawer(), false)
  assert.equal(title(), 'Settings')
  click(container.querySelectorAll('.settings-item').find(row => /^People/.test(row.textContent)))
  assert.equal(title(), 'People')
  history.back()
  assert.equal(title(), 'Settings')
  assert.equal(drawer(), false)
  history.back()
  assert.equal(drawer(), true)
  assert.equal(history.deadBacks, 0)
})

// A reload's saved place for PROJECT, for the length of `run`.
async function withSaved(value, run) {
  const saved = new Map([['mobius:project-open:project-1', JSON.stringify(value)]])
  globalThis.sessionStorage = {
    getItem: key => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key),
  }
  try { return await run(saved) } finally { delete globalThis.sessionStorage }
}

function historyWrap(history) {
  return node => h(HistoryDismissProvider, {
    openHistoryDismiss: history.open,
    closeHistoryDismiss: history.close,
    unregisterHistoryDismiss: history.unregister,
  }, node)
}

function openRestored({ history = shellHistory(), onStartChat } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [{ id: 7, title: 'Plan the launch', has_messages: true }])
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [])
  const wrap = historyWrap(history)
  const mounted = mount(h(ProjectWorkspace, {
    project: PROJECT,
    inFront: true,
    onStartChat,
    chatActions: {},
    renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
  }), { wrap: node => wrap(h(QueryClientProvider, { client }, node)) })
  // The restored chat is deleted elsewhere, which closes the last item. The
  // cache tells its readers a tick later.
  const deleteChat = () => act(async () => {
    client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  return { ...mounted, deleteChat }
}

const drawerShown = container => /is-open/.test(container.querySelector('.project-nav-overlay').className)

test('losing the last item a reload restored does not start a chat', () => withSaved({ tabs: ['chat:7'], activeTab: 'chat:7', files: null }, async () => {
  let started = 0
  const { container, deleteChat } = openRestored({ onStartChat: () => { started += 1 } })
  await deleteChat()
  assert.equal(container.querySelectorAll('.test-chat').length, 0, 'nothing is left open')
  assert.equal(started, 0, 'the project was already opened; losing its last item starts nothing')
}))

test('a reload with the Files drawer in front comes back on the drawer, and Back steps out of Files', () => withSaved({ tabs: ['chat:7'], activeTab: 'chat:7', files: 'files', drawer: true }, saved => {
  const history = shellHistory()
  const { container } = openRestored({ history })
  assert.ok(drawerShown(container), 'the drawer is in front, not the chat behind it')
  assert.equal(JSON.parse(saved.get('mobius:project-open:project-1')).drawer, true)
  assert.equal(history.entries.length, 1)
  history.back()
  assert.ok(drawerShown(container), 'Back leaves Files and stays in the drawer')
  assert.doesNotMatch(container.querySelector('.project-nav').className, /is-in/)
  assert.deepEqual(history.entries, [])
}))

test('a reload with an item in front comes back on the item, and Back returns to the drawer', () => withSaved({ tabs: ['chat:7'], activeTab: 'chat:7', files: 'files', drawer: false }, () => {
  const history = shellHistory()
  const { container } = openRestored({ history })
  assert.equal(drawerShown(container), false)
  history.back()
  assert.ok(drawerShown(container))
  assert.match(container.querySelector('.project-nav').className, /is-in/, 'on its Files level')
  assert.equal(history.deadBacks, 0)
}))

test('with two projects side by side, Ctrl+P opens only the focused one’s finder, and one Back closes it', () => {
  const history = shellHistory()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const other = { ...PROJECT, id: 'project-2', name: 'Garden' }
  for (const project of [PROJECT, other]) {
    client.setQueryData(projectQueries.keys.chats(project.id), [])
    client.setQueryData(projectQueries.keys.artifacts(project.id), [])
  }
  const pane = (project, inFront) => h(ProjectWorkspace, { project, inFront, visible: true, requestedTab: { tab: 'results', key: 1 }, renderChat: () => null })
  const wrap = historyWrap(history)
  mount(h('div', null, pane(PROJECT, true), pane(other, false)), { wrap: node => wrap(h(QueryClientProvider, { client }, node)) })
  // The finder draws over the page (a portal on the body).
  const finders = () => document.body.querySelectorAll('.global-search').length
  const before = history.entries.length
  keyOnWindow({ key: 'p', ctrlKey: true, preventDefault() {} })
  assert.equal(finders(), 1, 'one finder')
  assert.equal(history.entries.length, before + 1, 'one Back step')
  history.back()
  assert.equal(finders(), 0, 'one Back returns to the workspace')
})

test('a reload after the last item went from under the drawer comes back on the empty drawer, without starting a chat', () => withSaved({ tabs: ['chat:7'], activeTab: 'chat:7', files: null }, async saved => {
  let started = 0
  const onStartChat = () => { started += 1 }
  const { container, deleteChat } = openRestored({ onStartChat })
  click(barBack(container))
  await deleteChat()
  assert.ok(drawerShown(container), 'the drawer stays open')
  assert.deepEqual(JSON.parse(saved.get('mobius:project-open:project-1')), { tabs: [], activeTab: '', files: null, drawer: true, newChats: [] })
  unmountAll()
  const reloaded = openRestored({ onStartChat })
  assert.ok(drawerShown(reloaded.container), 'the reload shows the drawer again')
  assert.equal(reloaded.container.querySelectorAll('.test-chat').length, 0, 'with nothing open')
  assert.equal(started, 0, 'and starts no chat')
}))

// The shell passes `inFront` only to the focused project (workspacePlacement).
function openFresh({ inFront, onStartChat }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [])
  const workspace = focused => h(ProjectWorkspace, {
    project: PROJECT,
    inFront: focused,
    visible: true,
    onStartChat,
    chatActions: {},
    renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
  })
  const mounted = mount(workspace(inFront), { wrap: node => h(QueryClientProvider, { client }, node) })
  return { ...mounted, focus: () => mounted.rerender(workspace(true)) }
}

test('a project visible beside the focused one starts no chat until it is focused', async () => {
  let started = 0
  const view = openFresh({ inFront: false, onStartChat: async () => { started += 1; return { id: 9 } } })
  assert.equal(started, 0, 'it waits')
  view.focus()
  await act(async () => {})
  assert.equal(started, 1, 'focused, it opens on a chat')
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), ['9'])
})

test('a focused project with nothing open starts one chat and shows it as its own item', async () => {
  let started = 0
  const view = openFresh({ inFront: true, onStartChat: async () => { started += 1; return { id: 9 } } })
  await act(async () => {})
  assert.equal(started, 1)
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), ['9'], 'the chat is the project’s item in front')
})

test('a phone opened on a file shows it, named in the bar', () => {
  const { container } = openOnPhone({ tab: 'file:notes/plan.md', key: 1 })
  assert.equal(drawerShown(container), false, 'the file is in front, the drawer closed')
  assert.equal(inFrontTitle(container), 'plan.md')
})

test('a reload with two same-named files restores them, each read with its folder', () => withSaved({ tabs: ['file:notes/plan.md', 'file:drafts/plan.md'], activeTab: 'file:drafts/plan.md', files: null, drawer: false }, () => {
  const { container } = openRestored()
  assert.equal(drawerShown(container), false, 'the file in front is shown, the drawer closed')
  assert.equal(inFrontTitle(container), 'plan.md · drafts')
}))

// A link guest's own tab (SharedProjectWorkspace) has no shell around it and
// so no history owner: the browser's Back there leaves the page, as before,
// and the project's own buttons still step through it.
test('without the shell’s history, a phone project still steps with its own button', () => {
  const { container } = openOnPhone({ tab: 'artifact:site', key: 1 })
  click(barBack(container))
  assert.ok(drawerShown(container))
  click(artifactTile(container, 'Site'))
  assert.equal(drawerShown(container), false, 'its icon returns to the item')
})

// The shell's side of a tab request (Shell.jsx): it holds the request until
// the project reports it shown, and the project's tab can close and open
// again in the same shell.
function openInShell() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [{ id: 7, title: 'Plan the launch', has_messages: true }])
  client.setQueryData(projectQueries.keys.artifacts(PROJECT.id), [])
  const shell = { ask: null, open: null }
  function Shell() {
    const [request, setRequest] = React.useState(null)
    const [open, setOpen] = React.useState(true)
    shell.ask = tab => setRequest({ projectId: PROJECT.id, tab, key: Math.random() })
    shell.open = setOpen
    shell.request = request
    return open ? h(ProjectWorkspace, {
      project: PROJECT,
      inFront: true,
      chatActions: {},
      requestedTab: request,
      onTabRequestHandled: handled => setRequest(current => settleTabRequest(current, handled)),
      renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
    }) : null
  }
  const mounted = mount(h(Shell), { wrap: node => h(QueryClientProvider, { client }, node) })
  return { ...mounted, shell }
}

test('a chat the shell asked for and then left stays behind when the project is reopened', () => withSaved({ tabs: ['file:notes.md'], activeTab: 'file:notes.md', files: null, drawer: false }, () => {
  const view = openInShell()
  act(() => view.shell.ask('chat:7'))
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), ['7'], 'the chat asked for is in front')
  assert.equal(view.shell.request, null, 'and the request is met')
  click(barBack(view.container))
  click(view.container.querySelector('.drawer__apps-card-open'))
  // The project's tab closes and opens again from All projects.
  act(() => view.shell.open(false))
  act(() => view.shell.open(true))
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), [], 'the chat does not come back in front')
  assert.equal(view.container.querySelectorAll('.project-artifacts').length, 1, 'the page it was left on does')
  // A new request is honored.
  act(() => view.shell.ask('chat:7'))
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), ['7'])
}))

// Files in front on a phone, with one file that can be built. `build` answers
// each request the menu's "Build as" sends.
async function buildFromFiles(build) {
  const answer = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
  const unanswered = globalThis.fetch
  globalThis.fetch = async (url, options = {}) => {
    if (options.method === 'POST') return build(answer)
    if (/\/files\?/.test(url)) return answer({ entries: [{ name: 'page.jsx', path: 'page.jsx', type: 'file', size: 3 }] })
    return unanswered(url, options)
  }
  const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  try {
    const { container } = openRestored()
    await settle()
    const actions = button(container, 'Actions for page.jsx')
    actions.getBoundingClientRect = () => ({ left: 0, bottom: 0 })
    click(actions)
    click(document.body.querySelectorAll('button').find(node => node.textContent.includes('Build as')))
    await settle()
    return container
  } finally {
    globalThis.fetch = unanswered
  }
}

const FILES_IN_FRONT = { tabs: ['chat:7'], activeTab: 'chat:7', files: 'files', drawer: true }

test('a file built from a phone’s Files opens in front of the list', () => withSaved(FILES_IN_FRONT, async () => {
  const container = await buildFromFiles(answer => answer({ id: 'page' }))
  assert.equal(drawerShown(container), false)
  assert.equal(container.querySelectorAll('.artifact-workspace').length, 1)
}))

test('a build that fails from a phone’s Files says so in the list, which stays in front', () => withSaved(FILES_IN_FRONT, async () => {
  const container = await buildFromFiles(answer => answer({ detail: 'The builder is busy.' }, 409))
  assert.ok(drawerShown(container))
  assert.deepEqual(container.querySelector('.project-nav-overlay').querySelectorAll('.projects-error').map(node => node.textContent), ['The builder is busy.'])
  assert.equal(container.querySelectorAll('.projects-error').length, 1, 'and not also on the page behind it')
}))
