import test from 'node:test'
import assert from 'node:assert/strict'
import * as tabModel from '../tabModel.js'
import * as paneModel from '../paneModel.js'

// A chat someone shared with the owner lives on another Möbius and opens in its
// own tab, like any chat, keyed by `received:<invitation>`.

test('a chat shared with the owner has a tab of its own, tied to no project', () => {
  const tab = tabModel.receivedChatTab('invite-7')
  assert.deepEqual(tab, { kind: 'remote-chat', id: 'received:invite-7' })
  assert.deepEqual(tabModel.tabNavTarget(tab), { view: 'remote-chat', opts: { inviteId: 'invite-7' } })
  const ws = paneModel.seedFromFlatTabs([tab])
  const route = paneModel.focusedContentRoute(ws)
  assert.equal(route.view, 'remote-chat')
  assert.equal(route.projectId, null)
  assert.equal(route.remoteChatRef, 'received:invite-7')
  assert.deepEqual(tabModel.tabFromContentRoute(route), tab)
  // Closing a project never takes it along, whatever the project is called.
  assert.ok(paneModel.paneOf(paneModel.closeProjectTabs(ws, 'received'), tabModel.tabKey(tab)))
})

test('Standard shows a shared chat as its one screen, also under an open project', () => {
  const tab = tabModel.receivedChatTab('invite-7')
  let ws = paneModel.setSingleScreen(paneModel.seedFromFlatTabs([]), tab)
  assert.equal(paneModel.activeContentRoute({ ...ws, viewMode: 'single' }).remoteChatRef, tab.id)
  ws = paneModel.openProject({ ...ws, viewMode: 'single' }, 'garden')
  assert.equal(paneModel.activeContentRoute(ws).view, 'project')
  assert.equal(paneModel.activeContentRoute(paneModel.openProject(ws, null)).remoteChatRef, tab.id)
})

test('a saved tab for a remote project’s own chat goes: that chat opens in its project', () => {
  const saved = { v: 1, viewMode: 'panes', layout: 'pA', focusedPaneId: 'pA', nextId: 2, panes: { pA: {
    id: 'pA', activeTabKey: 'remote-chat:received:invite-7', tabs: [
      { kind: 'remote-chat', id: 'remote-invite-1:chat-9' },
      { kind: 'remote-chat', id: 'broken' },
      { kind: 'remote-chat', id: 'received:' },
      { kind: 'remote-chat', id: 'received:invite-7' },
    ],
  } } }
  assert.deepEqual(paneModel.flatten(paneModel.parseWorkspace(JSON.stringify(saved))), [tabModel.receivedChatTab('invite-7')])
})
