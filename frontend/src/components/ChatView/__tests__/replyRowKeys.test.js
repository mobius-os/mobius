/* A late runtime read that names an older saved answer must never give two
 * transcript rows one React key: React then adds a copy of the older answer on
 * every render until the chat is reloaded. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { assistantReplyGroups } from '../assistantReplies.js'
import { deriveActiveAssistantSelection } from '../activeAssistantSelection.js'
import { shouldAdoptRuntimeAssistantOwner } from '../chatRuntimeState.js'
import {
  chooseActiveAssistantDataKey,
  promoteAssistantStreamWithFollowingMessages,
  streamItemsToAssistantPayload,
} from '../streamPromotion.js'

const savedAnswer = (id, ts, content) => ({
  role: 'assistant', id, ts, ...streamItemsToAssistantPayload([{ type: 'text', content }]),
})
const liveItems = [{ type: 'text', content: 'The images are published.' }]

/** Mirrors ChatView's key derivation for one render and its layout effect. */
function renderReplyKeys(view) {
  const selection = deriveActiveAssistantSelection({
    turnActive: view.turnActive,
    messages: view.messages,
    streamItems: view.streamItems,
    streamAssistantMessageId: view.streamId,
    activeAssistantMessageId: view.activeId,
    findBridgeIndex: () => -1,
  })
  const { activeMirrorMsg, activeMirrorMsgIdx, showActiveAssistantSurface } = selection
  const ownerId = activeMirrorMsg?.id || view.streamId || view.activeId
  const key = chooseActiveAssistantDataKey({
    latched: view.latch,
    mirroredMsg: activeMirrorMsg,
    mirrorIndex: activeMirrorMsgIdx,
    hasLivePayload: selection.hasLiveAssistantPayload,
    appendIndex: view.messages.length,
    ownerId,
    ownerDisplayKey: ownerId ? view.displayKeys.get(ownerId) : null,
  })
  const appended = showActiveAssistantSurface && activeMirrorMsgIdx < 0
  const activeIndex = !showActiveAssistantSurface ? -1
    : appended ? view.messages.length : activeMirrorMsgIdx
  const groups = assistantReplyGroups(
    appended ? [...view.messages, { role: 'assistant', id: ownerId, blocks: [] }] : view.messages,
    { activeIndex, activeKey: key, displayKeys: view.displayKeys },
  )
  if (showActiveAssistantSurface && ownerId) view.displayKeys.set(ownerId, key)
  if (showActiveAssistantSurface && view.latch?.key !== key) view.latch = { key, ownerId, mirrorKey: null }
  return [...new Set(groups.values())].map(group => group.rows[0].key)
}

function assertUniqueKeys(keys, when) {
  assert.equal(new Set(keys).size, keys.length, `${when}: ${keys.join(', ')}`)
}

test('a late read naming the previous answer during a new turn keeps row keys unique', () => {
  const view = {
    messages: [{ role: 'user', cid: 'u1', ts: 1, content: 'merge it' }, savedAnswer('previous', 2, 'Merged.')],
    turnActive: true, streamItems: liveItems, streamId: 'current', activeId: 'current',
    latch: null, displayKeys: new Map(),
  }
  assertUniqueKeys(renderReplyKeys(view), 'live answer')
  view.activeId = 'previous'
  assertUniqueKeys(renderReplyKeys(view), 'late read')
  view.activeId = 'current'
  for (let render = 0; render < 3; render += 1) {
    assertUniqueKeys(renderReplyKeys(view), `after the late read, render ${render}`)
  }
})

test('a late read from before a steer cut keeps the sealed answer and the continuation apart', () => {
  const sealedItems = [{ type: 'text', content: 'I will put the plan in one Page.' }]
  const view = {
    messages: [{ role: 'user', cid: 'u1', ts: 1, content: 'plan it' }],
    turnActive: true, streamItems: sealedItems, streamId: 'run', activeId: 'run',
    latch: null, displayKeys: new Map(),
  }
  renderReplyKeys(view)
  view.messages = promoteAssistantStreamWithFollowingMessages(view.messages, {
    items: sealedItems, assistantMessageId: 'run',
    followingMessages: [{ role: 'user', cid: 'u2', ts: 3, content: 'a page only', steered: true }],
  })
  Object.assign(view, { latch: null, streamItems: liveItems, streamId: 'run:assistant:1', activeId: 'run:assistant:1' })
  assertUniqueKeys(renderReplyKeys(view), 'continuation')
  view.activeId = 'run'
  assertUniqueKeys(renderReplyKeys(view), 'late read')
  view.activeId = 'run:assistant:1'
  assertUniqueKeys(renderReplyKeys(view), 'after the late read')
})

test('reply rows fall back to their own identity rather than repeat a key', () => {
  const messages = [savedAnswer('a', 1, 'One'), { role: 'user', cid: 'u', ts: 2 }, savedAnswer('b', 3, 'Two')]
  const displayKeys = new Map([['a', 'assistant-9'], ['b', 'assistant-9']])
  const keys = [...assistantReplyGroups(messages, { displayKeys }).values()].map(group => group.rows[0].key)
  assert.deepEqual(keys, ['assistant-9', 'b'])

  const active = [...assistantReplyGroups(messages, { displayKeys, activeIndex: 2, activeKey: 'assistant-9' }).values()]
    .map(group => group.rows[0].key)
  assert.deepEqual(active, ['a', 'assistant-9'], 'the active row keeps its scroll-anchor key')
})

test('a latched key is reused only for the answer it was made for', () => {
  const latched = { key: 'assistant-7', ownerId: 'current', mirrorKey: null }
  const previous = savedAnswer('previous', 2, 'Merged.')
  assert.equal(chooseActiveAssistantDataKey({
    latched, mirroredMsg: previous, mirrorIndex: 1, hasLivePayload: false, appendIndex: 7, ownerId: 'previous',
  }), 'previous')
  assert.equal(chooseActiveAssistantDataKey({
    latched, mirroredMsg: previous, mirrorIndex: 1, hasLivePayload: false, appendIndex: 7,
    ownerId: 'previous', ownerDisplayKey: 'assistant-5',
  }), 'assistant-5', 'an answer that already painted keeps its key')
  assert.equal(chooseActiveAssistantDataKey({
    latched, mirroredMsg: null, mirrorIndex: -1, hasLivePayload: true, appendIndex: 8, ownerId: 'current',
  }), 'assistant-7')
  assert.equal(chooseActiveAssistantDataKey({
    latched: { key: 'assistant-7', mirrorKey: null }, mirroredMsg: null, mirrorIndex: -1,
    hasLivePayload: true, appendIndex: 8, ownerId: 'current',
  }), 'assistant-7', 'a latch made before the id was known still belongs to the live answer')
})

test('a running read cannot move the active answer back to a saved one under a live stream', () => {
  const messages = [savedAnswer('previous', 2, 'Merged.')]
  const read = extra => shouldAdoptRuntimeAssistantOwner({ runtimeRunning: true, localAuthoritative: true, messages, ...extra })
  assert.equal(read({ runtimeOwnerId: 'previous', liveStreamOwnerId: 'current' }), false)
  assert.equal(read({ runtimeOwnerId: 'previous', liveStreamOwnerId: 'current', authoritativeRefresh: true }), false)
  assert.equal(read({ runtimeOwnerId: 'next', liveStreamOwnerId: 'current' }), true, 'an unsaved new run is adopted')
  assert.equal(read({ runtimeOwnerId: 'previous', liveStreamOwnerId: null }), true, 'without a live stream the server decides')
  assert.equal(read({ runtimeOwnerId: 'previous', liveStreamOwnerId: 'previous' }), true)
})
