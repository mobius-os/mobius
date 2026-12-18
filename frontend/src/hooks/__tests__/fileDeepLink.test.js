/* Back from a cold-opened file link reaches the empty-chat home in both modes. */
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

test('Back from a direct file link with no previous chat lands on a new chat and keeps other tabs', async () => {
  const listeners = new Map()
  const search = `?${new URLSearchParams({ file: '/data/notes.txt' })}`
  globalThis.window = {
    location: { pathname: '/shell/', search, href: `https://localhost/shell/${search}` },
    innerWidth: 390, innerHeight: 844,
    addEventListener: (type, callback) => listeners.set(type, callback),
    removeEventListener: (type, callback) => { if (listeners.get(type) === callback) listeners.delete(type) },
  }
  globalThis.location = window.location
  globalThis.document = { body: { style: {} } }
  globalThis.localStorage = memoryStorage()
  globalThis.sessionStorage = memoryStorage()
  delete globalThis.navigation
  const [{ default: useNavigation }, paneModel, tabModel] = await Promise.all([
    import('../useNavigation.js'),
    import('../../components/Shell/paneModel.js'),
    import('../../components/Shell/tabModel.js'),
  ])
  const fileKey = tabModel.tabKey(tabModel.fileTab('/data/notes.txt'))

  for (const mode of ['single', 'panes']) {
    const entries = []
    let index = -1
    globalThis.history = {
      get state() { return entries[index]?.state ?? null },
      replaceState(state, _title, url) {
        if (index < 0) { entries.push({ state, url }); index = 0 } else entries[index] = { state, url: url ?? entries[index].url }
      },
      pushState(state, _title, url) { entries.splice(++index); entries.push({ state, url }) },
      back() { index -= 1; listeners.get('popstate')?.() },
      forward() { index += 1; listeners.get('popstate')?.() },
    }
    // A retained workspace from an install with no chats: only an app tab.
    const saved = paneModel.setViewMode(paneModel.seedFromFlatTabs([{ kind: 'app', id: 7 }]), mode)
    const workspaceStateRef = { current: { ws: saved, undo: null } }
    const dispatchWorkspace = action => {
      workspaceStateRef.current = paneModel.workspaceReducer(workspaceStateRef.current, action)
    }
    const landings = []
    // Shell owns chat creation; like its New chat, it opens the new chat in the focused pane.
    const openEmptyChatHomeRef = {
      current: () => {
        landings.push(mode)
        const ws = workspaceStateRef.current.ws
        dispatchWorkspace({ type: 'OPEN_TAB', paneId: ws.focusedPaneId, tab: { kind: 'chat', id: 'new-chat' }, activate: true })
      },
    }
    const mounted = renderHook(useNavigation, {
      workspace: saved, workspaceStateRef, dispatchWorkspace,
      visiblePaneIds: new Set(Object.keys(saved.panes)), blobValid: true,
      replaceImplicitBootTab: false, dragActiveRef: { current: false }, openEmptyChatHomeRef,
    })
    assert.equal(paneModel.activeContentRoute(workspaceStateRef.current.ws).filePath, '/data/notes.txt', mode)
    assert.equal(entries[1].state.route.view, 'file', mode)

    history.back()
    const route = paneModel.activeContentRoute(workspaceStateRef.current.ws)
    assert.equal(route.view, 'chat', mode)
    if (mode === 'single') {
      // Standard's null slot is already the New Chat landing.
      assert.equal(route.chatId, null)
      assert.deepEqual(landings, [])
    } else {
      assert.equal(route.chatId, 'new-chat')
      assert.deepEqual(landings, ['panes'])
      const keys = Object.values(workspaceStateRef.current.ws.panes).flatMap(pane => pane.tabs.map(tabModel.tabKey))
      assert.ok(keys.includes('app:7') && keys.includes(fileKey), 'unrelated tabs stay open')
    }
    mounted.unmount()
  }
})
