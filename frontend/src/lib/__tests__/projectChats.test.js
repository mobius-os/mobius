import test from 'node:test'
import assert from 'node:assert/strict'
import { listedProjectChats, liveProjectChat, projectChatActionsFor, projectChatIsListed, projectChatStatus, projectChatTabLabel } from '../projectChats.js'

test('a working project chat shows its live title and Working… instead of New chat · Empty', () => {
  const stale = { id: 'c1', title: null, has_messages: false, archived_at: null }
  const live = { id: 'c1', title: 'Fix the cover page', has_messages: true, running: true, archived_at: null }
  const chat = liveProjectChat(stale, live)
  assert.equal(chat.title, 'Fix the cover page')
  assert.equal(projectChatStatus(chat), 'Working…')
})

test('without a live row the project row stands as fetched', () => {
  const chat = liveProjectChat({ id: 'c1', title: 'Draft', has_messages: false })
  assert.equal(chat.title, 'Draft')
  assert.equal(projectChatStatus(chat), 'Empty')
})

test('an idle chat with messages needs no status word; archive still shows', () => {
  assert.equal(projectChatStatus({ has_messages: true }), null)
  assert.equal(projectChatStatus({ has_messages: true, archived_at: '2026-10-27' }), 'Archived')
})

test('project chat tabs are named for the chat so truncation keeps the title', () => {
  assert.equal(projectChatTabLabel({ title: 'Fix the cover page', projectName: 'Thesis' }), 'Fix the cover page')
  assert.equal(projectChatTabLabel({ title: null, projectName: 'Thesis' }), 'Thesis · New chat')
})

test('Remove from project is offered only once a project is known not to be shared', () => {
  const remove = () => {}
  const actions = { onPin() {}, onRemoveFromProject: remove }

  assert.equal(projectChatActionsFor(actions, { confined: false }).onRemoveFromProject, remove)
  assert.equal(projectChatActionsFor(actions, { confined: true }).onRemoveFromProject, undefined)
  assert.equal(projectChatActionsFor(actions, undefined).onRemoveFromProject, undefined)
  assert.equal(projectChatActionsFor(actions, { confined: true }).onPin, actions.onPin)
  assert.equal(projectChatActionsFor(undefined, { confined: true }), undefined)
})

test("an untouched blank is the project's New chat, not one of its chats, unless pinned", () => {
  const blank = { id: 'c1', has_messages: false }
  assert.equal(projectChatIsListed(blank), false)
  assert.equal(projectChatIsListed(blank, new Set(['c1'])), true)
  assert.equal(projectChatIsListed({ ...blank, running: true }), true)
  assert.equal(projectChatIsListed({ ...blank, has_messages: true }), true)
  assert.equal(projectChatIsListed({ ...blank, unsent: true }), true)
})

test("a project's listed chats take the live list's facts over its own stale rows", () => {
  const rows = [{ id: 'c1', has_messages: false }, { id: 'c2', has_messages: false }, { id: 'c3', has_messages: false }]
  const live = new Map([['c1', { id: 'c1', title: 'Plan', has_messages: true }]])
  assert.deepEqual(listedProjectChats(rows, live, new Set(['c3'])).map(chat => [chat.id, chat.title || null]), [['c1', 'Plan'], ['c3', null]])
  assert.deepEqual(listedProjectChats(rows), [])
  assert.deepEqual(listedProjectChats(undefined), [])
})
