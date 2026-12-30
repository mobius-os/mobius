import { test } from 'node:test'
import assert from 'node:assert/strict'
import { authorMark, chatPeople, messageAuthorship, queuedAuthorship, samePerson } from '../chatPeople.js'
import { otherPeople, peopleLineText } from '../peopleLine.js'
import { ownerMessageBatch } from '../chatRuntimeState.js'

const owner = (content, handle = '@sam') => ({ role: 'user', content, _author: { role: 'owner', handle, member: null } })
const guest = (content, handle = '@alice') => ({ role: 'user', content, _author: { role: 'guest', handle, member: 'm1' } })
const plain = content => ({ role: 'user', content })
const reply = content => ({ role: 'assistant', content })
const isPerson = message => message.role === 'user'

test('a chat names authors once anyone but the owner has written', () => {
  assert.equal(chatPeople([plain('a'), owner('b'), reply('c')], isPerson).several, false)
  // Only a guest's rows are loaded: they must not read as the owner's own.
  assert.equal(chatPeople([guest('hi'), reply('c'), guest('and this')], isPerson).several, true)
  const both = chatPeople([plain('before sharing'), guest('hi'), owner('hello')], isPerson)
  assert.equal(both.several, true)
  assert.equal(both.ownerHandle, '@sam')
  assert.deepEqual(both.handles, ['@sam', '@alice'])
})

test('the owner sees their own messages on the right and a guest’s on the left', () => {
  assert.deepEqual(messageAuthorship(owner('x')), { own: true, handle: '', label: '' })
  assert.deepEqual(messageAuthorship(plain('x'), undefined, '@sam'), { own: true, handle: '', label: '' })
  assert.deepEqual(messageAuthorship(guest('x')), { own: false, handle: '@alice', label: '' })
})

test('a guest sees their own messages on the right and everyone else’s on the left', () => {
  const viewer = { role: 'guest', handle: '@Alice' }
  assert.equal(messageAuthorship(guest('x'), viewer).own, true)
  assert.equal(messageAuthorship(guest('x', '@bob'), viewer).own, false)
  assert.equal(messageAuthorship(owner('x'), viewer).own, false)
  assert.deepEqual(messageAuthorship(plain('x'), viewer, '@sam'), { own: false, handle: '@sam', label: '' })
})

test('a message still on its way is already the viewer’s own', () => {
  const alice = { role: 'guest', handle: '@Alice' }
  const sending = { ...plain('x'), ...authorMark(alice) }
  assert.deepEqual(messageAuthorship(sending, alice, '@sam'), { own: true, handle: '', label: '' })
  assert.equal(samePerson(sending, guest('x')), true)
  assert.equal(samePerson(sending, plain('the owner’s')), false)
  assert.equal(queuedAuthorship(sending, alice).mayEdit, true)
  assert.deepEqual(authorMark(), {})
})

test('a guest whose handle is unknown never claims another person’s message', () => {
  assert.equal(messageAuthorship(guest('x'), { role: 'guest', handle: '' }).own, false)
})

test('a message nobody in the chat wrote names its sender, never the owner', () => {
  const alice = { role: 'guest', handle: '@alice' }
  for (const [mark, label] of [
    [{ _browser_grant_id: 'g1' }, 'A guest in a shared browser'],
    [{ _initiated_by_app_id: 7 }, 'An app'],
    [{ _agent_input: true }, 'Another agent'],
  ]) {
    const sent = { ...plain('x'), ...mark }
    assert.deepEqual(messageAuthorship(sent, undefined, '@sam'), { own: false, handle: '', label })
    assert.deepEqual(messageAuthorship(sent, alice, '@sam'), { own: false, handle: '', label })
    assert.equal(samePerson(sent, owner('y')), false)
    assert.equal(samePerson(sent, sent), true)
    // In the queue it is not a guest's to change. The owner keeps both.
    assert.deepEqual(queuedAuthorship(sent, alice), { label, mayEdit: false, mayCancel: false })
    assert.deepEqual(queuedAuthorship(sent), { label: '', mayEdit: true, mayCancel: true })
  }
})

test('one provider batch keeps each person in their own bubble', () => {
  const batch = (message, index) => ({ ...message, provider_batch: { id: 'b1', index, count: 2 } })
  const mixed = [batch(owner('one'), 0), batch(guest('two'), 1)]
  assert.equal(ownerMessageBatch(mixed, 0), null)
  const single = [batch(guest('one'), 0), batch(guest('two'), 1)]
  assert.deepEqual(ownerMessageBatch(single, 0), { start: 0, end: 1, first: true })
  assert.equal(samePerson(plain('a'), owner('b')), true)
})

test('the people line names everyone but the viewer', () => {
  assert.equal(peopleLineText(otherPeople(['@sam', '@alice'], undefined, '@sam')), 'With @alice')
  assert.equal(peopleLineText(otherPeople(['@sam', '@alice', '@bob'], { role: 'guest', handle: '@bob' }, '@sam')), 'With @sam and @alice')
  assert.equal(peopleLineText(['@a', '@b', '@c', '@d', '@A']), 'With @a, @b and 2 more')
  assert.equal(peopleLineText([]), '')
})

test('a queued row offers its changes only to whoever may make them', () => {
  const alice = { role: 'guest', handle: '@alice' }
  const bob = { role: 'guest', handle: '@bob' }
  // A guest changes only their own row; an unstamped row in their view is
  // their own, not yet read back.
  assert.deepEqual(queuedAuthorship(guest('hi'), alice), { label: '', mayEdit: true, mayCancel: true })
  assert.deepEqual(queuedAuthorship(plain('hi'), alice), { label: '', mayEdit: true, mayCancel: true })
  assert.deepEqual(queuedAuthorship(guest('hi'), bob), { label: '@alice', mayEdit: false, mayCancel: false })
  assert.deepEqual(queuedAuthorship(owner('hi'), alice), { label: '@sam', mayEdit: false, mayCancel: false })
  // The owner removes a guest's row but never rewrites their words.
  assert.deepEqual(queuedAuthorship(guest('hi')), { label: '@alice', mayEdit: false, mayCancel: true })
  assert.deepEqual(queuedAuthorship(owner('hi')), { label: '', mayEdit: true, mayCancel: true })
})

test('a guest sees the owner’s picture by her rows written before sharing', () => {
  // ChatView passes the session's owner handle when no stamped owner row names her.
  assert.deepEqual(messageAuthorship(plain('from before'), { role: 'guest', handle: '@alice' }, '@sam'),
    { own: false, handle: '@sam', label: '' })
})
