/* A project is a place of its own: its chats open only inside it, and leaving it
   returns to the workspace beneath (paneModel.openProject). */
import test from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'

function memoryStorage(initial = {}) {
  const values = new Map(Object.entries(initial))
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  }
}

async function open({ mode, projectOf = {} }) {
  const listeners = new Map()
  globalThis.window = {
    location: { pathname: '/shell/', search: '', href: 'https://localhost/shell/' },
    innerWidth: 1000, innerHeight: 800,
    addEventListener: (type, callback) => listeners.set(type, callback),
    removeEventListener: (type, callback) => { if (listeners.get(type) === callback) listeners.delete(type) },
  }
  globalThis.location = window.location
  globalThis.document = { body: { style: {} } }
  globalThis.localStorage = memoryStorage()
  globalThis.sessionStorage = memoryStorage()
  delete globalThis.navigation
  const entries = []
  let index = -1
  globalThis.history = {
    get state() { return entries[index]?.state ?? null },
    replaceState(state, _title, url) {
      if (index < 0) { entries.push({ state, url }); index = 0 } else entries[index] = { state, url: url ?? entries[index].url }
    },
    pushState(state, _title, url) { entries.splice(++index); entries.push({ state, url }) },
    back() { index -= 1; listeners.get('popstate')?.() },
  }
  const [{ default: useNavigation }, paneModel] = await Promise.all([
    import('../useNavigation.js'), import('../../components/Shell/paneModel.js'),
  ])
  const chat = { kind: 'chat', id: 'mine' }
  const saved = paneModel.setViewMode(
    paneModel.setSingleScreen(paneModel.seedFromFlatTabs([chat]), chat), mode,
  )
  const workspaceStateRef = { current: { ws: saved, undo: null } }
  const shown = []
  const props = () => ({
    workspace: paneModel.paintedWorkspace(workspaceStateRef.current.ws), workspaceStateRef,
    dispatchWorkspace: action => { workspaceStateRef.current = paneModel.workspaceReducer(workspaceStateRef.current, action) },
    visiblePaneIds: new Set(Object.keys(saved.panes)), blobValid: true,
    replaceImplicitBootTab: false, dragActiveRef: { current: false },
    showInProjectRef: { current: id => { if (projectOf[id]) shown.push(id); return projectOf[id] ?? null } },
  })
  const mounted = renderHook(useNavigation, props())
  return {
    paneModel, shown, saved,
    ws: () => workspaceStateRef.current.ws,
    route: () => paneModel.activeContentRoute(workspaceStateRef.current.ws),
    navTo: (...args) => { mounted.result.current.navTo(...args); mounted.rerender(props()) },
    back: () => { history.back(); mounted.rerender(props()) },
    unmount: () => mounted.unmount(),
  }
}

for (const mode of ['single', 'panes']) {
  test(`a project's chat opens inside its project, whoever opens it (${mode})`, async () => {
    const shell = await open({ mode, projectOf: { theirs: 'p1' } })
    shell.navTo('chat', { chatId: 'theirs' })
    assert.equal(shell.route().view, 'project')
    assert.equal(shell.route().projectId, 'p1')
    assert.deepEqual(shell.shown, ['theirs'])
    assert.equal(shell.paneModel.paneOf(shell.ws(), 'chat:theirs'), null, 'and never as a tab of this Möbius')
    shell.unmount()
  })

  test(`leaving a project, by Back or by opening something else, shows the workspace as it was (${mode})`, async () => {
    const shell = await open({ mode })
    shell.navTo('project', { projectId: 'p1' })
    assert.equal(shell.route().view, 'project')
    shell.navTo('project', { projectId: 'p2' })
    assert.equal(shell.ws().project, 'p2', 'one project at a time')
    shell.back()
    assert.equal(shell.route().projectId, 'p1')
    shell.back()
    assert.equal(shell.route().view, 'chat')
    assert.deepEqual(shell.ws(), shell.saved)

    shell.navTo('project', { projectId: 'p1' })
    shell.navTo('projects')
    assert.equal(shell.route().view, 'projects')
    assert.equal(shell.ws().project, undefined)
    shell.unmount()
  })

  test(`Back to a chat that has since joined a project goes to it there (${mode})`, async () => {
    const projectOf = {}
    const shell = await open({ mode, projectOf })
    shell.navTo('chat', { chatId: 'other' })
    shell.navTo('projects')
    projectOf.other = 'p1'
    shell.back()
    assert.equal(shell.route().view, 'project')
    assert.equal(shell.route().projectId, 'p1')
    shell.unmount()
  })

  test(`a chat someone shared opens outside the project, and Back returns to the project (${mode})`, async () => {
    const shell = await open({ mode })
    shell.navTo('project', { projectId: 'p1' })
    shell.navTo('remote-chat', { inviteId: 'invite-7' })
    assert.equal(shell.route().view, 'remote-chat')
    assert.equal(shell.route().remoteChatRef, 'received:invite-7')
    assert.equal(shell.ws().project, undefined)
    shell.back()
    assert.equal(shell.route().view, 'project')
    assert.equal(shell.route().projectId, 'p1')
    shell.unmount()
  })
}
