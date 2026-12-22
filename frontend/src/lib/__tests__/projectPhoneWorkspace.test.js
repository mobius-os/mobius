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
const { default: ProjectNav } = await vite.ssrLoadModule('/src/components/Projects/ProjectNav.jsx')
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

function openGroup(container) {
  return container.querySelectorAll('section').find(section => section.getAttribute('aria-label') === 'Open') || null
}

function button(container, label) {
  return container.querySelectorAll('button').find(node => node.getAttribute('aria-label') === label) || null
}

test('a phone’s drawer lists the open items, and Close on a result unmounts it', () => {
  const view = openOnPhone({ tab: 'artifact:site', key: 1 })
  const { container } = view
  assert.equal(container.querySelector('.project-tabs__strip'), null, 'a phone has no tab strip')
  assert.equal(container.querySelectorAll('.project-tabs__panel').length, 1, 'the result is open')
  const rows = openGroup(container)
  assert.ok(rows, 'the drawer has an Open list')
  assert.match(rows.textContent, /Site/)
  click(button(container, 'Close Site'))
  assert.equal(openGroup(container), null, 'nothing is left open')
  assert.equal(container.querySelectorAll('.project-tabs__panel').length, 0, 'the closed result is no longer mounted')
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
    assert.match(openGroup(container).textContent, /Artifacts.*Site.*Notes.*Plan the launch/)
    assert.deepEqual(container.querySelectorAll('.test-chat').map(node => node.textContent), ['7'], 'only the chat in front loads')
    assert.equal(started, 0)
    const panels = () => container.querySelectorAll('.project-tabs__panel').length
    assert.equal(panels(), 1, 'a restored result behind the chat does not start running')
    click(openGroup(container).querySelectorAll('button').find(row => row.textContent === 'Site'))
    assert.equal(panels(), 2, 'it starts when shown')
  } finally {
    delete globalThis.sessionStorage
  }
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
  click(button(container, 'Project menu'))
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

test('Escape that something in front of the drawer already used leaves the drawer open', () => {
  let closed = 0
  const nav = open => h(ProjectNav, {
    project: PROJECT,
    title: PROJECT.name,
    items: [],
    overlay: { open, onClose: () => { closed += 1 } },
  })
  mount(nav(true))
  keyOnWindow({ key: 'Escape', defaultPrevented: true })
  assert.equal(closed, 0, 'the finder’s own Escape closes only the finder')
  keyOnWindow({ key: 'Escape', defaultPrevented: false })
  assert.equal(closed, 1)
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
  return mount(h(ProjectWorkspace, {
    project: PROJECT,
    inFront: true,
    onStartChat,
    chatActions: {},
    renderChat: chatId => h('div', { className: 'test-chat' }, chatId),
  }), { wrap: node => wrap(h(QueryClientProvider, { client }, node)) })
}

const drawerShown = container => /is-open/.test(container.querySelector('.project-nav-overlay').className)

test('closing the last item a reload restored does not start a chat', () => withSaved({ tabs: ['chat:7'], activeTab: 'chat:7', files: null }, () => {
  let started = 0
  const { container } = openRestored({ onStartChat: () => { started += 1 } })
  click(button(container, 'Close Plan the launch'))
  assert.equal(openGroup(container), null, 'nothing is left open')
  assert.equal(started, 0, 'the project was already opened; closing its last item starts nothing')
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
  const finders = () => document.body.querySelectorAll('.project-quick-open').length
  const before = history.entries.length
  keyOnWindow({ key: 'p', ctrlKey: true, preventDefault() {} })
  assert.equal(finders(), 1, 'one finder')
  assert.equal(history.entries.length, before + 1, 'one Back step')
  history.back()
  assert.equal(finders(), 0, 'one Back returns to the workspace')
})

test('a reload after closing the last item from the drawer comes back on the empty drawer, without starting a chat', () => withSaved({ tabs: ['chat:7'], activeTab: 'chat:7', files: null }, saved => {
  let started = 0
  const onStartChat = () => { started += 1 }
  const { container } = openRestored({ onStartChat })
  click(button(container, 'Project menu'))
  click(button(container, 'Close Plan the launch'))
  assert.ok(drawerShown(container), 'closing from the drawer leaves the drawer open')
  assert.deepEqual(JSON.parse(saved.get('mobius:project-open:project-1')), { tabs: [], activeTab: '', files: null, drawer: true })
  unmountAll()
  const reloaded = openRestored({ onStartChat })
  assert.ok(drawerShown(reloaded.container), 'the reload shows the drawer again')
  assert.equal(openGroup(reloaded.container), null, 'with nothing open')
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
  click(button(view.container, 'Project menu'))
  click(button(view.container, 'Close New chat'))
  await act(async () => {})
  assert.equal(started, 1, 'closing it starts no other')
})

// Building the Open list reads every open file's title, drawer closed or not.
test('a phone opened on a file shows it, and its drawer lists it under Open', () => {
  const { container } = openOnPhone({ tab: 'file:notes/plan.md', key: 1 })
  assert.equal(drawerShown(container), false, 'the file is in front, the drawer closed')
  click(button(container, 'Project menu'))
  assert.match(openGroup(container).textContent, /plan\.md/)
  assert.ok(button(container, 'Close plan.md'))
})

test('a reload with two same-named files restores them, each read with its folder', () => withSaved({ tabs: ['file:notes/plan.md', 'file:drafts/plan.md'], activeTab: 'file:drafts/plan.md', files: null, drawer: false }, () => {
  const { container } = openRestored()
  assert.equal(drawerShown(container), false, 'the file in front is shown, the drawer closed')
  click(button(container, 'Project menu'))
  assert.match(openGroup(container).textContent, /plan\.md · notes.*plan\.md · drafts/)
}))

// A link guest's own tab (SharedProjectWorkspace) has no shell around it and
// so no history owner: the browser's Back there leaves the page, as before,
// and the project's own buttons still step through it.
test('without the shell’s history, a phone project still steps with its own buttons', () => {
  const { container } = openOnPhone({ tab: 'artifact:site', key: 1 })
  click(button(container, 'Project menu'))
  assert.ok(drawerShown(container))
  click(openGroup(container).querySelectorAll('button').find(row => row.textContent === 'Site'))
  assert.equal(drawerShown(container), false, 'an Open row returns to the item')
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

test('a chat the shell asked for and then closed stays closed when the project is reopened', () => withSaved({ tabs: ['file:notes.md'], activeTab: 'file:notes.md', files: null, drawer: false }, () => {
  const view = openInShell()
  act(() => view.shell.ask('chat:7'))
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), ['7'], 'the chat asked for is in front')
  assert.equal(view.shell.request, null, 'and the request is met')
  click(button(view.container, 'Project menu'))
  click(button(view.container, 'Close Plan the launch'))
  // The project's tab closes and opens again from All projects.
  act(() => view.shell.open(false))
  act(() => view.shell.open(true))
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), [], 'the closed chat does not come back')
  click(button(view.container, 'Project menu'))
  assert.ok(button(view.container, 'Close notes.md'), 'the saved file is still open')
  // A new request is honored.
  act(() => view.shell.ask('chat:7'))
  assert.deepEqual(view.container.querySelectorAll('.test-chat').map(node => node.textContent), ['7'])
}))
