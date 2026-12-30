import { test } from 'node:test'
import assert from 'node:assert/strict'
import * as tabModel from '../tabModel.js'
import * as paneModel from '../paneModel.js'

// A chat on another Möbius opens in its own tab, like any chat: one of a remote
// project keyed by `<remote project id>:<chat id>`, one shared with the owner
// by `received:<invitation>`.

test('a remote chat tab round-trips its project and chat and routes to its own view', () => {
  const tab = tabModel.remoteChatTab('remote-invite-1', 'chat-9')
  assert.deepEqual(tab, { kind: 'remote-chat', id: 'remote-invite-1:chat-9' })
  assert.deepEqual(tabModel.parseRemoteChatTabId(tab.id), { projectId: 'remote-invite-1', chatId: 'chat-9' })
  assert.equal(tabModel.parseRemoteChatTabId('nocolon'), null)
  assert.deepEqual(tabModel.tabNavTarget(tab), {
    view: 'remote-chat', opts: { projectId: 'remote-invite-1', chatId: 'chat-9' },
  })
})

test('a remote chat tab survives a restored workspace and projects its route', () => {
  const tab = tabModel.remoteChatTab('remote-invite-1', 'chat-9')
  const ws = paneModel.seedFromFlatTabs([tab, { kind: 'remote-chat', id: 'broken' }])
  assert.ok(paneModel.paneOf(ws, tabModel.tabKey(tab)))
  assert.equal(paneModel.paneOf(ws, 'remote-chat:broken'), null)
  const route = paneModel.focusedContentRoute(ws)
  assert.equal(route.view, 'remote-chat')
  assert.equal(route.projectId, 'remote-invite-1')
  assert.equal(route.remoteChatRef, 'remote-invite-1:chat-9')
})

test('the single-screen slot carries a remote chat', () => {
  let ws = paneModel.seedFromFlatTabs([])
  ws = paneModel.setSingleScreen(ws, { kind: 'remote-chat', id: 'remote-invite-1:chat-9' })
  assert.equal(paneModel.singleScreenKey(ws), 'remote-chat:remote-invite-1:chat-9')
  assert.equal(paneModel.singleScreenRoute(ws).remoteChatRef, 'remote-invite-1:chat-9')
})

test('closing a remote project closes its chats and results, and nothing else', () => {
  const projectId = 'remote-invite-1'
  const ws = paneModel.seedFromFlatTabs([
    tabModel.projectTab(projectId),
    tabModel.remoteChatTab(projectId, 'chat-9'),
    tabModel.artifactTab(projectId, 'site'),
    tabModel.remoteChatTab('remote-invite-2', 'chat-9'),
    tabModel.makeTab('chat', 'chat-9'),
  ])
  const next = paneModel.closeProjectTabs(ws, projectId)
  assert.deepEqual(paneModel.flatten(next).map(tabModel.tabKey).sort(), [
    'chat:chat-9', 'remote-chat:remote-invite-2:chat-9',
  ])
})

test('a chat shared with the owner has a tab of its own, tied to no project', () => {
  const tab = tabModel.receivedChatTab('invite-7')
  assert.deepEqual(tab, { kind: 'remote-chat', id: 'received:invite-7' })
  assert.deepEqual(tabModel.tabNavTarget(tab), { view: 'remote-chat', opts: { inviteId: 'invite-7' } })
  const ws = paneModel.seedFromFlatTabs([tab])
  const route = paneModel.focusedContentRoute(ws)
  assert.equal(route.projectId, null)
  assert.equal(route.remoteChatRef, 'received:invite-7')
  assert.deepEqual(tabModel.tabFromContentRoute(route), tab)
  // Closing a project never takes it along, whatever the project is called.
  assert.ok(paneModel.paneOf(paneModel.closeProjectTabs(ws, 'received'), tabModel.tabKey(tab)))
})
