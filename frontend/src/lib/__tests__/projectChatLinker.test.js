/* Which chats "Add an existing chat" offers. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { linkableChats } = await vite.ssrLoadModule('/src/components/Projects/ProjectChatLinker.jsx')
after(() => vite.close())

const CHATS = [
  { id: 'a', title: 'Trip plan', activity_at: '2026-12-03', has_messages: true, project: null },
  { id: 'b', title: 'Already here', activity_at: '2026-12-02', has_messages: true, project: { id: 'p' } },
  { id: 'c', title: 'Trip budget', activity_at: '2026-12-01', has_messages: true, project: { id: 'q', name: 'Other' } },
  { id: 'd', title: 'Blank', has_messages: false, project: null },
]
const ids = (...args) => linkableChats(CHATS, 'p', ...args).map(chat => chat.id)

test('it lists every chat with messages that is not in the project, newest first, and filters by name', () => {
  assert.deepEqual(ids(''), ['a', 'c'])
  assert.deepEqual(ids('budget'), ['c'])
  assert.deepEqual(ids('nothing'), [])
})

test('a chat just added keeps its place, so several can be added in a row', () => {
  assert.deepEqual(ids('', new Set(['b'])), ['a', 'b', 'c'])
})
