import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'

import {
  addCreatedChatToList,
  cachedDetailHoldsMessages,
  cachedDetailShowsBlank,
  createdChatDetailCache,
  currentReusableEmptyChat,
  detailIsUntouchedEmptyChat,
  enteredEmptySingleScreen,
  clearNewChatIntent,
  mergeChatListWithCreatedGuards,
  mintNewChatIntentId,
  nextNewChatIntent,
  newChatIsAllocating,
  newChatPresentationIsCurrent,
  resumedNewChatPresentation,
  readNewChatIntent,
  reconcileCreatedChatGuard,
  reconcileNewChatIntentCreate,
  rememberCreatedChat,
  resolveNewChatIntentId,
  resumableNewChatIntent,
  reusableChatDetailVerdict,
  reusableProjectChatDetailVerdict,
  reusableProjectEmptyChat,
  startingChatReusesBlank,
  validNewChatIntentId,
  withNewChatChoice,
  writeNewChatIntent,
} from '../newChatPolicy.js'
import { chatQueries } from '../../../hooks/queries.js'
import { chatDetailCacheValue } from '../../../lib/chatDetailCache.js'

const shellSource = readFileSync(new URL('../Shell.jsx', import.meta.url), 'utf8')
const chatViewSource = readFileSync(
  new URL('../../ChatView/ChatView.jsx', import.meta.url),
  'utf8',
)
const chatListSource = readFileSync(new URL('../../../lib/chatListPages.js', import.meta.url), 'utf8')
const clientSource = readFileSync(new URL('../../../api/client.js', import.meta.url), 'utf8')

const empty = (id, extra = {}) => ({
  id,
  has_messages: false,
  running: false,
  ...extra,
})

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i

test('New Chat intent id: valid UUID, unique, injectable, fail-safe', () => {
  const a = mintNewChatIntentId()
  const b = mintNewChatIntentId()
  assert.match(a, UUID_RE)
  assert.match(b, UUID_RE)
  assert.notEqual(a, b)
  // A valid injected source is used verbatim (client id == future chat id).
  assert.equal(
    mintNewChatIntentId({ randomUUID: () => '11111111-1111-4111-8111-111111111111' }),
    '11111111-1111-4111-8111-111111111111',
  )
  // A throwing or malformed source falls back to a valid manual v4 mint.
  assert.match(mintNewChatIntentId({ randomUUID: () => { throw new Error('nope') } }), UUID_RE)
  assert.match(mintNewChatIntentId({ randomUUID: () => 'not-a-uuid' }), UUID_RE)
})

test('resolveNewChatIntentId resumes every open intent, else mints fresh', () => {
  const mint = () => 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
  const pending = { chatId: '99999999-9999-4999-8999-999999999999', status: 'allocating' }
  // The pointer is independent of Web Storage: keep the id even when the
  // synchronous draft mirror is unavailable so IndexedDB can hydrate it.
  assert.equal(
    resolveNewChatIntentId(pending, { randomUUID: mint }),
    '99999999-9999-4999-8999-999999999999',
  )
  // Server allocation is not completion: away/back must still find the draft.
  assert.equal(
    resolveNewChatIntentId({ ...pending, status: 'materialized' }, { randomUUID: mint }),
    '99999999-9999-4999-8999-999999999999',
  )
  assert.equal(
    resolveNewChatIntentId({ ...pending, status: 'retired' }, { randomUUID: mint }),
    mint(),
  )
  // No pending intent -> fresh id.
  assert.equal(resolveNewChatIntentId(null, { randomUUID: mint }), mint())
})

test('New chat resumes its open intent until the list shows that chat in use', () => {
  const chatId = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
  const intent = { chatId, status: 'materialized' }
  const blank = { id: chatId, title: 'New chat', has_messages: false, running: false }
  assert.equal(resumableNewChatIntent(null, []), null)
  assert.equal(resumableNewChatIntent(intent, []), intent, 'a chat not listed may not exist yet')
  assert.equal(resumableNewChatIntent(intent, [blank]), intent)
  assert.equal(resumableNewChatIntent(intent, [{ ...blank, has_messages: true }]), null)
  assert.equal(resumableNewChatIntent(intent, [{ ...blank, running: true }]), null)
  assert.equal(resumableNewChatIntent(intent, [blank], { streamingChatIds: new Set([chatId]) }), null)
  assert.equal(resumableNewChatIntent(intent, [blank], { recoveredChatIds: new Set([chatId]) }), null)
})

test('a chat whose cached transcript holds messages is used, whatever the list says', () => {
  const chatId = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
  const intent = { chatId, status: 'materialized' }
  const holdsMessages = id => id === chatId
  assert.equal(resumableNewChatIntent(intent, [], { holdsMessages }), null, 'not listed yet')
  assert.equal(resumableNewChatIntent(intent, [empty(chatId)], { holdsMessages }), null, 'listed as empty')
  assert.equal(currentReusableEmptyChat([empty(chatId)], { activeChatId: chatId, holdsMessages }), null)
  assert.equal(cachedDetailHoldsMessages(undefined), false)
  assert.equal(cachedDetailHoldsMessages({ messages: [], pending_messages: [] }), false)
  assert.equal(cachedDetailHoldsMessages({ messages: [{}] }), true)
  assert.equal(cachedDetailHoldsMessages({ messages: [], pending_messages: [{}] }), true)
})

test('reconcileNewChatIntentCreate rotates only on authoritative conflicts', () => {
  const mint = () => 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
  const id = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
  assert.deepEqual(
    reconcileNewChatIntentCreate(id, 'empty', { randomUUID: mint }),
    { action: 'accept', chatId: id },
  )
  for (const verdict of ['occupied', 'tombstoned']) {
    assert.deepEqual(
      reconcileNewChatIntentCreate(id, verdict, { randomUUID: mint }),
      { action: 'rotate', chatId: mint() },
    )
  }
  for (const verdict of ['missing', 'uncertain', 'error']) {
    assert.deepEqual(
      reconcileNewChatIntentCreate(id, verdict, { randomUUID: mint }),
      { action: 'retry', chatId: id },
    )
  }
})

test('a superseded create waiter cannot rotate the reopened New Chat draft', () => {
  const settle = shellSource.match(
    /async function settleDraftFirstNewChat\(presentation\) \{([\s\S]*?)\n  \}\n\n  settleDraftFirstNewChatRef\.current/,
  )?.[1] || ''
  assert.match(settle,
    /if \(decision\.action === 'rotate'\) \{\s*await rotateDraftFirstNewChat\(presentation, decision\.chatId\)\s*return/,
    'a conflict always resolves through the one rotation path')
  const rotate = shellSource.match(
    /async function rotateDraftFirstNewChat\(presentation, rotatedId\) \{([\s\S]*?)\n  \}\n\n  rotateDraftFirstNewChatRef\.current/,
  )?.[1] || ''

  const ownerCheck = rotate.indexOf(
    'if (!draftFirstPresentationIsCurrent(presentation)) {',
  )
  const intentCheck = rotate.indexOf(
    "if (String(newChatIntentRef.current?.chatId ?? '') !== intentId) return",
  )
  const draftRead = rotate.indexOf('readComposerDraft(intentId)')
  const durableDraftRead = rotate.indexOf('await readComposerDraftAsync(intentId)')
  const draftCopy = rotate.indexOf('persistComposerDraft(')
  const pointerMove = rotate.indexOf(
    "rememberOpenNewChatIntent({ chatId: rotatedId, status: 'allocating', replaces: intentId })",
  )

  assert.ok(ownerCheck >= 0, 'rotation must claim the live presentation')
  for (const [name, position] of [
    ['intent ownership check', intentCheck],
    ['durable draft read', durableDraftRead],
    ['draft copy', draftCopy],
    ['intent pointer move', pointerMove],
  ]) {
    assert.ok(position > ownerCheck,
      `${name} must happen only after the waiter claims the live presentation`)
  }
  assert.ok(draftRead < 0, 'conflict rotation must not trust only the synchronous mirror')
  const checksBeforeRead = rotate.slice(0, durableDraftRead)
    .match(/draftFirstPresentationIsCurrent\(presentation\)/g)?.length || 0
  const checksAfterRead = rotate.slice(durableDraftRead, draftCopy)
    .match(/draftFirstPresentationIsCurrent\(presentation\)/g)?.length || 0
  assert.equal(checksBeforeRead, 1)
  assert.equal(checksAfterRead, 1,
    'rotation must reclaim presentation ownership after durable hydration')
})

test('a conflict that arrives off-screen rotates silently once the owner returns', () => {
  const rotate = shellSource.match(
    /async function rotateDraftFirstNewChat\(presentation, rotatedId\) \{([\s\S]*?)\n  \}\n\n  rotateDraftFirstNewChatRef\.current/,
  )?.[1] || ''
  const defer = rotate.match(/const deferRotation = \(\) => \{([\s\S]*?)\n    \}/)?.[1] || ''
  assert.match(defer, /\{ \.\.\.current, rotateTo: rotatedId \}/,
    'the background conflict remembers its rotation decision')
  assert.doesNotMatch(defer, /failure|failedNewChatPresentation|rememberOpenNewChatIntent/,
    'a background conflict must not surface a failure or Retry the owner never saw')
  assert.match(shellSource,
    /const resuming = resumedNewChatPresentation\(session,[\s\S]*?if \(!resuming\) return[\s\S]*?rotateDraftFirstNewChatRef\.current\?\.\(resuming, session\.rotateTo\)/,
    'returning applies the remembered rotation without re-sending the conflicting id')
})

test('a remembered conflict resumes wherever its chat is visible again', () => {
  const session = {
    token: 7,
    chatId: 'client-owned',
    rotateTo: 'replacement',
    materialized: false,
    viewMode: 'panes',
    paneId: 'left',
    paneActiveKey: 'chat:client-owned',
  }
  const visible = {
    viewMode: 'panes',
    activeView: 'chat',
    activeChatId: 'client-owned',
    focusedPaneId: 'right',
    paneActiveKey: 'chat:client-owned',
  }

  assert.equal(resumedNewChatPresentation(session, {
    ...visible, activeChatId: 'other',
  }), null, 'another chat is visible: keep remembering')
  assert.equal(resumedNewChatPresentation(session, {
    ...visible, activeView: 'canvas', activeChatId: null,
  }), null)
  assert.equal(resumedNewChatPresentation({ ...session, rotateTo: null }, visible), null,
    'nothing remembered: nothing to resume')

  // The tab moved to another pane: the rotation still applies there, and the
  // resumed session owns that view so the rotation does not defer again.
  const moved = resumedNewChatPresentation(session, visible)
  assert.equal(newChatPresentationIsCurrent(session, visible), false)
  assert.equal(moved.rotateTo, null)
  assert.equal(moved.token, session.token)
  assert.equal(newChatPresentationIsCurrent(moved, visible), true)

  const standard = {
    viewMode: 'single',
    activeView: 'chat',
    activeChatId: 'client-owned',
    focusedPaneId: null,
    paneActiveKey: null,
  }
  const switched = resumedNewChatPresentation(session, standard)
  assert.deepEqual([switched.viewMode, switched.paneId, switched.paneActiveKey],
    ['single', null, null])
  assert.equal(newChatPresentationIsCurrent(switched, standard), true)
})

test('an accepted allocation activates the already-mounted canonical composer', () => {
  const settle = shellSource.match(
    /async function settleDraftFirstNewChat\(presentation\) \{([\s\S]*?)\n  \}\n\n  settleDraftFirstNewChatRef\.current/,
  )?.[1] || ''
  const accepted = settle.slice(settle.indexOf("if (decision.action !== 'accept')"))
  const activate = accepted.indexOf('materialized: true')
  assert.ok(activate >= 0,
    'allocation activates the ChatView already mounted on the final id')
  assert.doesNotMatch(accepted, /navTo\(|applyModeDestination\(/,
    'normal allocation must not navigate or replace its canonical destination')
  assert.doesNotMatch(accepted, /await readComposerDraftAsync\(intentId\)/,
    'normal allocation must not re-read a draft merely to transfer it between composers')
  assert.match(chatViewSource,
    /const provisionalNewChat = !!newChatSession[\s\S]*if \(hidden \|\| provisionalNewChat\) return/,
    'the canonical view pauses only its server activation while the row is provisional')
})

test('a provisional Send becomes one durable handoff and retries on proven recovery', () => {
  const queue = shellSource.match(
    /const queueDraftFirstNewChat = useCallback\(\(input\) => \{([\s\S]*?)\n  \}, \[requestComposer, retryDraftFirstNewChat\]\)/,
  )?.[1] || ''
  const stage = queue.indexOf('stageVerifiedNewChatHandoff(')
  const verify = queue.indexOf('if (!staged)')
  const submitted = queue.indexOf('submitted: true')
  assert.ok(stage >= 0 && verify > stage && submitted > verify,
    'the UI must claim a queued send only after its autosend marker reads back')

  assert.match(chatViewSource,
    /handleProvisionalNewChatSubmit[\s\S]*await settingsSaveTailRef\.current[\s\S]*onNewChatSubmit\?\.\(input\)/,
    'the canonical composer owns provisional Send and waits for any settings save')
  assert.match(chatViewSource,
    /submissionBlocked=\{[\s\S]*?!activationSettled[\s\S]*?providerSwitching[\s\S]*?!!newChatSession\?\.submitted[\s\S]*?\}/,
    'an unsettled activation or verified queued snapshot cannot be submitted')
  assert.match(chatViewSource, /will send when Möbius reconnects/)

  assert.match(shellSource, /const recoveryGeneration = useRecoveryGeneration\(\)/)
  assert.match(
    shellSource,
    /shouldRetryNewChatAllocation\(presentation, recoveryGeneration\)[\s\S]*?retryDraftFirstNewChat\(\)/,
    'allocation retries only after the shared reachability owner proves recovery',
  )
  assert.match(
    shellSource,
    /failedNewChatPresentation\([\s\S]*?current,[\s\S]*?result\.verdict/,
    'a late create failure must merge the live presentation and preserve submitted state',
  )
  assert.match(
    shellSource,
    /stageComposerHandoff\(rotatedId, autoSendDraft, \{ autoSend: true \}\)/,
    'an authoritative id rotation must move the queued handoff to its new owner',
  )
})

test('a queued first Send continues in the same ChatView after allocation', () => {
  assert.match(shellSource,
    /if \(!session\?\.materialized \|\| !session\.submitted[\s\S]*activeView !== 'chat'[\s\S]*String\(activeChatId\) !== String\(session\.chatId\)[\s\S]*readComposerHandoff\(session\.chatId\)\.autoSendDraft[\s\S]*requestComposer\(session\.chatId, \{[\s\S]*draft: autoSendDraft,[\s\S]*submit: true/,
    'a queued send resumes when its own materialized chat becomes visible, not only at allocation completion')
  assert.match(shellSource,
    /requestComposer\(session\.chatId, \{\s*draft: autoSendDraft,\s*submit: true,\s*\}\)[\s\S]{0,400}?newChatPresentationRef\.current = null\s*setNewChatPresentation\(current => \(\s*current\?\.token === session\.token \? null : current/,
    'the queued Send handoff retires the creation so a later New Chat is never swallowed by refocus')
  assert.match(chatViewSource,
    /if \(hidden \|\| provisionalNewChat\) return\s*const request = pendingComposerSubmit/,
    'a restored stored handoff must not send before its chat row exists')
  assert.match(chatViewSource,
    /if \(loading \|\| loadError \|\| !activationSettled \|\| providerSwitching\) return[\s\S]*consumeComposerHandoff\(chatId, request\.text/,
    'durable queued intent is not consumed before the restored runtime can accept it')
  assert.match(chatViewSource,
    /onSubmit=\{provisionalNewChat \? handleProvisionalNewChatSubmit : handleSubmit\}/,
    'the one composer switches from provisional queueing to ordinary Send without remounting')
  assert.doesNotMatch(shellSource,
    /releaseNewChatPresentationToken|handoffRequested/,
    'normal first Send must not coordinate a second composer handoff')
  assert.match(
    chatViewSource,
    /if \(request\.storedHandoff\) \{[\s\S]*?consumeComposerHandoff[\s\S]*?doSend\(text\)[\s\S]*?onComposerRequestHandled\?\.\(request\.token\)/,
    'the destination must acknowledge the explicit handoff after starting its send',
  )
})

class MemoryStorage {
  constructor(values = {}) { this.values = new Map(Object.entries(values)) }
  getItem(key) { return this.values.get(key) ?? null }
  setItem(key, value) { this.values.set(key, String(value)) }
  removeItem(key) { this.values.delete(key) }
}

test('the open New Chat pointer is valid, tab-scoped, and owner-checked on clear', () => {
  const storage = new MemoryStorage()
  const id = '99999999-9999-4999-8999-999999999999'
  assert.equal(validNewChatIntentId(id), true)
  assert.equal(validNewChatIntentId('not-a-chat'), false)
  assert.equal(writeNewChatIntent({ chatId: id, status: 'materialized' }, storage), true)
  assert.deepEqual(readNewChatIntent(storage), { chatId: id, status: 'materialized' })
  assert.equal(clearNewChatIntent('other', storage), false)
  assert.deepEqual(readNewChatIntent(storage), { chatId: id, status: 'materialized' })
  assert.equal(clearNewChatIntent(id, storage), true)
  assert.equal(readNewChatIntent(storage), null)

  storage.setItem('new-chat-intent', JSON.stringify({ chatId: 'bad', status: 'allocating' }))
  assert.equal(readNewChatIntent(storage), null)
})

test('New Chat intent ids are canonicalized before storage and allocation', () => {
  const storage = new MemoryStorage()
  const upper = 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'
  const lower = upper.toLowerCase()

  assert.equal(mintNewChatIntentId({ randomUUID: () => upper }), lower)
  assert.equal(resolveNewChatIntentId({
    chatId: upper,
    status: 'failed',
  }), lower)
  assert.equal(writeNewChatIntent({ chatId: upper, status: 'allocating' }, storage), true)
  assert.deepEqual(readNewChatIntent(storage), {
    chatId: lower,
    status: 'allocating',
  })
  assert.equal(clearNewChatIntent(upper, storage), true)
})

test('New Chat presentation ownership is the canonical destination from birth', () => {
  const presentation = {
    chatId: 'client-owned',
    materialized: false,
    viewMode: 'single',
  }
  const current = {
    viewMode: 'single',
    activeView: 'chat',
    activeChatId: 'client-owned',
  }

  for (const [change, expected] of [
    [{}, true],
    [{ viewMode: 'panes' }, false],
    [{ activeView: 'canvas' }, false],
    [{ activeChatId: 'other' }, false],
  ]) {
    assert.equal(newChatPresentationIsCurrent(presentation, {
      ...current, ...change,
    }), expected)
  }
  assert.equal(newChatPresentationIsCurrent({
    ...presentation, materialized: true,
  }, current), true, 'allocation does not change presentation ownership')

  const builderPresentation = {
    ...presentation,
    chatId: 'client-owned',
    viewMode: 'panes',
    paneId: 'left',
    paneActiveKey: 'chat:old',
  }
  const builderCurrent = {
    ...current,
    viewMode: 'panes',
    focusedPaneId: 'left',
    paneActiveKey: 'chat:old',
  }
  assert.equal(newChatPresentationIsCurrent(builderPresentation, builderCurrent), true)
  assert.equal(newChatPresentationIsCurrent(builderPresentation, {
    ...builderCurrent, focusedPaneId: 'right',
  }), false, 'focusing another pane supersedes its provisional composer')
  assert.equal(newChatPresentationIsCurrent(builderPresentation, {
    ...builderCurrent, paneActiveKey: 'app:42',
  }), false, 'selecting another tab in the origin pane supersedes it')

  const resolvedPresentation = {
    chatId: 'new',
    materialized: true,
    viewMode: 'single',
  }
  const resolvedCurrent = {
    viewMode: 'single',
    activeView: 'chat',
    activeChatId: 'new',
  }

  assert.equal(newChatPresentationIsCurrent(resolvedPresentation, resolvedCurrent), true)
  assert.equal(newChatPresentationIsCurrent(resolvedPresentation, {
    ...resolvedCurrent, activeView: 'canvas', activeChatId: null,
  }), false)
  assert.equal(newChatPresentationIsCurrent(resolvedPresentation, {
    ...resolvedCurrent, activeChatId: 'other',
  }), false)

})

test('empty-single policy fires only on the transition edge', () => {
  const chat = { kind: 'chat', id: '7' }
  assert.equal(enteredEmptySingleScreen(
    { viewMode: 'panes', singleScreen: null },
    { viewMode: 'single', singleScreen: null },
  ), true)
  assert.equal(enteredEmptySingleScreen(
    { viewMode: 'single', singleScreen: chat },
    { viewMode: 'single', singleScreen: null },
  ), true)
  assert.equal(enteredEmptySingleScreen(
    { viewMode: 'single', singleScreen: null },
    { viewMode: 'single', singleScreen: null },
  ), false)
  assert.equal(enteredEmptySingleScreen(
    { viewMode: 'panes', singleScreen: chat },
    { viewMode: 'panes', singleScreen: null },
  ), false)
})

test('only the active empty chat is eligible for client-side reuse', () => {
  const offscreen = empty('offscreen')
  const active = empty('active')

  assert.equal(currentReusableEmptyChat([offscreen, active], {
    activeChatId: 'active',
  }), active)
  assert.equal(currentReusableEmptyChat([offscreen], {
    activeChatId: 'active',
  }), null)
})

test('running, recovered, streaming, and populated active chats are rejected', () => {
  const options = { activeChatId: 'active' }
  assert.equal(currentReusableEmptyChat([empty('active', { running: true })], options), null)
  assert.equal(currentReusableEmptyChat([empty('active', { has_messages: true })], options), null)
  assert.equal(currentReusableEmptyChat([empty('active')], {
    ...options, recoveredChatIds: new Set(['active']),
  }), null)
  assert.equal(currentReusableEmptyChat([empty('active')], {
    ...options, streamingChatIds: new Set(['active']),
  }), null)
})

test('before the list loads, the active chat the open intent created is reused unlisted', () => {
  const id = '10000000-0000-4000-8000-000000000098'
  const intent = { chatId: id, status: 'materialized' }
  const early = { activeChatId: id, listLoaded: false, intent, showsBlank: () => true }
  assert.deepEqual(currentReusableEmptyChat([], early), { id })
  assert.deepEqual(currentReusableEmptyChat(undefined, early), { id })
  // Ids compare as the intent stores them (lowercased).
  assert.deepEqual(currentReusableEmptyChat([], { ...early, activeChatId: id.toUpperCase() }),
    { id: id.toUpperCase() })
  // A listed row still decides, as it always did.
  assert.equal(currentReusableEmptyChat([empty(id, { has_messages: true })], early), null)
  const listed = empty(id)
  assert.equal(currentReusableEmptyChat([listed], early), listed)
})

test('an unlisted active chat is otherwise never reused', () => {
  const id = '10000000-0000-4000-8000-000000000098'
  const intent = { chatId: id, status: 'materialized' }
  const early = { activeChatId: id, listLoaded: false, intent, showsBlank: () => true }
  // Its detail has not loaded, or does not show an untouched chat.
  assert.equal(currentReusableEmptyChat([], { ...early, showsBlank: () => false }), null)
  assert.equal(currentReusableEmptyChat([], { ...early, showsBlank: undefined }), null)
  // Loaded without it: deleted elsewhere, or beyond the first page.
  assert.equal(currentReusableEmptyChat([], { ...early, listLoaded: true }), null)
  // The default is the loaded list, so existing callers are unchanged.
  assert.equal(currentReusableEmptyChat([], { ...early, listLoaded: undefined }), null)
  // No intent, or one not yet created (or failed): only the server row proves it exists.
  assert.equal(currentReusableEmptyChat([], { ...early, intent: null }), null)
  assert.equal(currentReusableEmptyChat([], { ...early, intent: { ...intent, status: 'allocating' } }), null)
  assert.equal(currentReusableEmptyChat([], { ...early, intent: { ...intent, status: 'failed' } }), null)
  // An intent for another chat.
  assert.equal(currentReusableEmptyChat([], {
    ...early, intent: { chatId: '10000000-0000-4000-8000-000000000099', status: 'materialized' },
  }), null)
  // Known to hold messages, streaming, or recovering.
  assert.equal(currentReusableEmptyChat([], { ...early, holdsMessages: () => true }), null)
  assert.equal(currentReusableEmptyChat([], { ...early, streamingChatIds: new Set([id]) }), null)
  assert.equal(currentReusableEmptyChat([], { ...early, recoveredChatIds: new Set([id]) }), null)
})

test('only a complete, untouched cached detail shows a blank', () => {
  const blank = chatDetailCacheValue({
    messages: [], total: 0, offset: 0, pending_messages: [], provider: 'codex',
    created_by_app_id: null, session_id: null,
  })
  assert.equal(cachedDetailShowsBlank(blank), true)
  for (const detail of [
    undefined,
    null,
    {},
    chatDetailCacheValue({}),
    { ...blank, messages: [{}], total: 1 },
    { ...blank, total: 1 },
    { ...blank, pending_messages: [{}] },
    { ...blank, running: true },
    { ...blank, pending_question_id: 'q' },
    { ...blank, chatInfo: { ...blank.chatInfo, session_id: 's' } },
    { ...blank, chatInfo: { ...blank.chatInfo, created_by_app_id: 4 } },
  ]) assert.equal(cachedDetailShowsBlank(detail), false)
})

test('id comparison is stable across numeric and string representations', () => {
  const active = empty(7)
  assert.equal(currentReusableEmptyChat([active], {
    activeChatId: '7',
  }), active)
})

// A project chat row as the project list reports it: its title is unlocked
// until the owner (or an app) names it.
const projectBlank = (id, extra = {}) => empty(id, { title_locked: false, ...extra })

test('project New chat nominates its newest untouched chat instead of adding a blank', () => {
  const used = projectBlank('used', { has_messages: true })
  const newest = projectBlank('newest')
  const older = projectBlank('older')
  assert.equal(reusableProjectEmptyChat([used, newest, older]), newest)
  assert.equal(reusableProjectEmptyChat([used]), null)
  assert.equal(reusableProjectEmptyChat([]), null)
  assert.equal(reusableProjectEmptyChat(undefined), null)
})

test('project New chat never nominates an archived, running, recovered, or streaming chat', () => {
  assert.equal(reusableProjectEmptyChat([
    projectBlank('archived', { archived_at: '2026-10-01T00:00:00Z' }),
  ]), null)
  assert.equal(reusableProjectEmptyChat([projectBlank('running', { running: true })]), null)
  assert.equal(reusableProjectEmptyChat([projectBlank(7)], {
    recoveredChatIds: new Set(['7']),
  }), null)
  assert.equal(reusableProjectEmptyChat([projectBlank('streaming'), projectBlank('idle')], {
    streamingChatIds: new Set(['streaming']),
  })?.id, 'idle')
})

test('project New chat never reopens a blank the owner pinned or named to keep', () => {
  const kept = projectBlank('kept', { title: 'Release notes', title_locked: true })
  const pinned = projectBlank(8)
  const blank = projectBlank('blank')
  assert.equal(reusableProjectEmptyChat([kept, blank])?.id, 'blank')
  assert.equal(reusableProjectEmptyChat([pinned, blank], {
    pinnedChatIds: new Set(['8']),
  })?.id, 'blank')
  assert.equal(reusableProjectEmptyChat([kept, pinned], {
    pinnedChatIds: new Set([8]),
  }), null)
  // A template-named chat is not locked; its first message names it.
  assert.equal(
    reusableProjectEmptyChat([projectBlank('template', { title: 'Site plan' })])?.id,
    'template',
  )
  // A row that does not say whether its name is locked counts as kept.
  assert.equal(reusableProjectEmptyChat([empty('unknown')]), null)
})

function untouchedDetail(extra = {}) {
  return {
    total: 0,
    messages: [],
    pending_messages: [],
    running: false,
    pending_question_id: null,
    session_id: null,
    created_by_app_id: null,
    ...extra,
  }
}

test('fresh detail accepts only a fully untouched empty chat', () => {
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail()), true)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ total: 1 })), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ messages: [{}] })), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ pending_messages: [{}] })), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ running: true })), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ pending_question_id: 'q' })), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ session_id: 'session' })), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ created_by_app_id: 7 })), false)
})

test('fresh detail fails closed on partial or malformed responses', () => {
  assert.equal(detailIsUntouchedEmptyChat(null), false)
  assert.equal(detailIsUntouchedEmptyChat({ messages: [], pending_messages: [] }), false)
  assert.equal(detailIsUntouchedEmptyChat(untouchedDetail({ total: '0' })), false)
  const { created_by_app_id: _owner, ...missingOwner } = untouchedDetail()
  assert.equal(detailIsUntouchedEmptyChat(missingOwner), false)
})

test('fresh detail probe separates occupied, missing, and uncertain rows', () => {
  assert.equal(reusableChatDetailVerdict({
    ok: true, status: 200, detail: untouchedDetail(),
  }), 'empty')
  assert.equal(reusableChatDetailVerdict({
    ok: true, status: 200, detail: untouchedDetail({ total: 1, messages: [{}] }),
  }), 'occupied')
  assert.equal(reusableChatDetailVerdict({
    ok: false, status: 404, detail: null,
  }), 'missing')
  assert.equal(reusableChatDetailVerdict({
    ok: false, status: 503, detail: null,
  }), 'uncertain')
  assert.equal(reusableChatDetailVerdict({
    ok: true, status: 200, detail: { messages: [], pending_messages: [] },
  }), 'uncertain')
})

test('project New chat rechecks a fresh read for a pin or owner name', () => {
  const keepable = extra => ({
    ok: true, status: 200, detail: untouchedDetail({ title_locked: false, pinned_at: null, ...extra }),
  })
  assert.equal(reusableProjectChatDetailVerdict(keepable()), 'empty')
  assert.equal(reusableProjectChatDetailVerdict(keepable({ title_locked: true })), 'kept')
  assert.equal(reusableProjectChatDetailVerdict(keepable({
    pinned_at: '2026-11-01T00:00:00Z',
  })), 'kept')
  assert.equal(reusableProjectChatDetailVerdict(keepable({ total: 1, messages: [{}] })), 'occupied')
  assert.equal(reusableProjectChatDetailVerdict({ ok: false, status: 404, detail: null }), 'missing')
  // A read that omits either fact cannot prove the chat was not kept.
  assert.equal(reusableProjectChatDetailVerdict({
    ok: true, status: 200, detail: untouchedDetail({ pinned_at: null }),
  }), 'uncertain')
  assert.equal(reusableProjectChatDetailVerdict({
    ok: true, status: 200, detail: untouchedDetail({ title_locked: false }),
  }), 'uncertain')
})

test('a restored project opens on its blank unless a read proves it used, so restores never pile up blanks', () => {
  assert.equal(startingChatReusesBlank('empty'), true)
  // A timed-out or partial read reuses the blank rather than minting another.
  assert.equal(startingChatReusesBlank('uncertain'), true)
  for (const verdict of ['occupied', 'kept', 'missing']) {
    assert.equal(startingChatReusesBlank(verdict), false, verdict)
  }
})

test('a canonical create response becomes an authoritative empty detail cache', () => {
  const cache = createdChatDetailCache({
    id: 'new',
    detail: untouchedDetail({
      id: 'new',
      provider: 'codex',
      created_by_app_id: null,
      agent_settings_json: null,
      effective_agent_settings: { model: 'gpt-current', effort: 'medium' },
      has_assistant_turns: false,
      auto_resume_on_limit: false,
      offset: 0,
      updated_at: '2026-07-30T12:00:00Z',
    }),
  })

  assert.deepEqual(cache, {
    restorationWindowComplete: true,
    updated_at: '2026-07-30T12:00:00Z',
    messages: [],
    pending_messages: [],
    pending_question_id: null,
    total: 0,
    offset: 0,
    running: false,
    chatInfo: {
      provider: 'codex',
      created_by_app_id: null,
      agent_settings_json: null,
      effective: { model: 'gpt-current', effort: 'medium' },
      has_assistant_turns: false,
      auto_resume_on_limit: false,
    },
  })
})

test('an older partial create response leaves the detail fetch path intact', () => {
  assert.equal(createdChatDetailCache({ id: 'old', messages: [] }), null)
})

test('a created chat enters the cache without displacing pinned chats', () => {
  const updatedAt = '2026-07-20T12:00:00.000Z'
  const result = addCreatedChatToList([
    { id: 'pinned', pinned_at: '2026-07-19T10:00:00.000Z' },
    { id: 'older', pinned_at: null },
  ], {
    id: 'new',
    title: 'New chat',
    updated_at: updatedAt,
    activity_at: null,
    pinned_at: null,
    has_messages: false,
    created_by_app_id: null,
    running: false,
    messages: [],
    detail: untouchedDetail(),
  })

  assert.deepEqual(result.map(chat => chat.id), ['pinned', 'new', 'older'])
  assert.equal(result[1].updated_at, updatedAt)
  assert.equal(result[1].has_messages, false)
  assert.equal('messages' in result[1], false)
  assert.equal('detail' in result[1], false)
})

test('ordinary chat selection closes navigation without waiting for chat paint', () => {
  const selectChat = shellSource.match(
    /function selectChat\(id, \{ focusComposer = true \} = \{\}\) \{([\s\S]*?)\n  \}/,
  )?.[1] || ''
  assert.match(selectChat, /navTo\('chat', \{ chatId: id \}\)/)
  assert.doesNotMatch(selectChat, /preserveDrawerPresentation/)
  assert.doesNotMatch(selectChat, /refreshChats/)
})

test('a late starter-chat allocation cannot replace an explicitly selected chat', async () => {
  // Execute Shell's actual asynchronous open path with the two awaited boundaries
  // controlled. The optional source override permits a one-off base-revision
  // comparison without modifying the shared worktree.
  const source = process.env.MOBIUS_NAV_SHELL_SOURCE
    ? readFileSync(process.env.MOBIUS_NAV_SHELL_SOURCE, 'utf8')
    : shellSource
  const start = source.indexOf('async function newChat(')
  const end = source.indexOf('\n  // Single screen owns one compose surface', start)
  assert.ok(start >= 0 && end > start)
  const openSource = source.slice(start, end)
  let releaseAllocation
  const allocation = new Promise(resolve => { releaseAllocation = resolve })
  let selected = null
  const navigationEpochRef = { current: 0 }
  const activeViewRef = { current: 'chat' }
  const activeChatIdRef = { current: null }
  const select = chatId => {
    navigationEpochRef.current += 1
    activeChatIdRef.current = chatId
    selected = chatId
  }
  const context = {
    navigationEpochRef,
    activeViewRef,
    activeChatIdRef,
    drawerPushedRef: { current: false },
    workspaceStateRef: { current: { ws: { focusedPaneId: 'pane-1' } } },
    resolveNewChatId: () => allocation,
    copyChatSettings: async () => ({ ok: true }),
    closeDrawer: () => {},
    applyModeDestination: route => select(route.chatId),
    navTo: (_view, route) => select(route.chatId),
  }
  runInNewContext(`${openSource}\nthis.openChat = newChat`, context)
  const starter = context.openChat({ expectedNavigationEpoch: 0 })
  select('existing-chat')
  releaseAllocation({ chatId: 'starter-chat', reason: null })
  assert.equal(await starter, null)
  assert.equal(selected, 'existing-chat', "the owner's later selection stays open")

  // An explicit New Chat is not an automatic bootstrap and must still navigate.
  assert.equal(await context.openChat(), 'starter-chat')
  assert.equal(selected, 'starter-chat')
})

test('deleting a final pane tab keeps its delayed replacement only while that pane remains empty', async () => {
  const start = shellSource.indexOf('async function newChat(')
  const end = shellSource.indexOf('\n  // Single screen owns one compose surface', start)
  assert.ok(start >= 0 && end > start)
  const deleteSource = shellSource.slice(
    shellSource.indexOf('async function deleteChat('),
    shellSource.indexOf('\n  async function renameChat(', shellSource.indexOf('async function deleteChat(')),
  )
  assert.ok(deleteSource.includes('await newChat('), 'exercise the production delete path')

  async function deleteAfter(changeWhilePending) {
    let releaseAllocation
    const allocation = new Promise(resolve => { releaseAllocation = resolve })
    let allocationStarted
    const started = new Promise(resolve => { allocationStarted = resolve })
    const navigationEpochRef = { current: 0 }
    const workspaceStateRef = { current: { ws: {
      viewMode: 'panes', focusedPaneId: 'builder',
      panes: { builder: { activeTabKey: 'chat:old' }, other: { activeTabKey: 'app:other' } },
    } } }
    let selected = null
    const noop = () => {}
    const context = {
      api: { chats: { remove: async () => ({ ok: true }) } },
      confirmChatDeleted: noop, clearComposerDraft: noop, retireOpenNewChatIntent: noop,
      chatQueries: { messages: { remove: noop } }, queryClient: {},
      navStackRef: { current: [] }, tombstoneRoute: noop,
      tabModel: { makeTab: (_type, id) => id, tabKey: id => id },
      dispatchWorkspace: () => { workspaceStateRef.current.ws.panes.builder.activeTabKey = null },
      workspaceStateRef, navigationEpochRef,
      activeViewRef: { current: 'chat' }, activeChatIdRef: { current: 'old' },
      drawerPushedRef: { current: false },
      resolveNewChatId: () => { allocationStarted(); return allocation },
      copyChatSettings: async () => ({ ok: true }),
      closeDrawer: noop, refreshChats: async () => {},
      applyModeDestination: route => { selected = route.chatId },
      navTo: (_view, route) => { selected = route.chatId },
    }
    runInNewContext(`${shellSource.slice(start, end)}\n${deleteSource}\nthis.deleteChat = deleteChat`, context)
    const deletion = context.deleteChat('old')
    await started
    // The CLOSE_TAB projection advances navigation after deleteChat took its
    // post-close snapshot; it is not a newer owner selection.
    navigationEpochRef.current += 1
    changeWhilePending?.(workspaceStateRef.current.ws)
    releaseAllocation({ chatId: 'replacement', reason: null })
    await deletion
    return selected
  }

  assert.equal(await deleteAfter(), 'replacement',
    'the close projection must not cancel its own delayed replacement')
  assert.equal(await deleteAfter(ws => { ws.panes.builder.activeTabKey = 'chat:chosen' }), null,
    'a newer tab takes the empty pane')
  assert.equal(await deleteAfter(ws => { ws.focusedPaneId = 'other' }), null,
    'a newly focused pane takes navigation ownership')
  assert.equal(await deleteAfter(ws => { ws.viewMode = 'single' }), null,
    'leaving pane mode cancels the pane replacement')
})

test('ordinary drawer refresh preserves cached rows after a transient failure', () => {
  assert.match(
    shellSource,
    /const refreshChats = useCallback\([\s\S]*?\.catch\(\(\) => queryClient\.getQueryData\(chatQueries\.keys\.all\) \|\| \[\]\)/,
  )
})

test('new-chat creation cancels stale list reads through a real AbortSignal', () => {
  const cancelAt = shellSource.indexOf('await queryClient.cancelQueries({')
  const createAt = shellSource.indexOf("api.chats.create({ title: 'New chat' })")
  assert.ok(cancelAt >= 0 && cancelAt < createAt,
    'the stale drawer read must be cancelled before the create request')
  assert.match(
    chatListSource,
    /async function readFirstPagesOnce\(\{ client, signal, timeoutMs, cache \} = \{\}, landed\)/,
  )
  assert.match(chatListSource, /const options = \{ signal, timeoutMs, cache \}/)
  assert.match(chatListSource, /api\.chats\.list\(options, query\.toString\(\)\)/)
  assert.match(clientSource, /list: \(options = \{\}, query = ''\) => apiFetch\(query \? `\/chats\?\$\{query\}` : '\/chats', options\)/)
})

test('the drawer transport aborts before creation can continue', async () => {
  const originalFetch = globalThis.fetch
  const sequence = []
  globalThis.fetch = (_url, options = {}) => new Promise(resolve => {
    sequence.push('list-started')
    options.signal?.addEventListener('abort', () => {
      sequence.push('list-aborted')
      // Resolve a non-success response instead of rejecting so apiFetch's
      // connectivity verifier does not start unrelated background work.
      resolve(new Response('[]', {
        status: 499,
        headers: { 'Content-Type': 'application/json' },
      }))
    }, { once: true })
  })

  try {
    const controller = new AbortController()
    const list = chatQueries.list.fetch({ signal: controller.signal })
    // The list's reads load with the first one, so the request starts a few
    // turns later; abort it once it is on the wire.
    while (!sequence.length) await new Promise(resolve => setTimeout(resolve, 0))
    controller.abort()
    await assert.rejects(list, /chats fetch failed: 499/)
    sequence.push('create-allowed')
    assert.deepEqual(sequence, [
      'list-started', 'list-aborted', 'create-allowed',
    ])
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('a stalled drawer list releases its reconnect barrier at the supplied deadline', async () => {
  const originalFetch = globalThis.fetch
  let deadlineAborted = false
  globalThis.fetch = (_url, options = {}) => new Promise(resolve => {
    options.signal?.addEventListener('abort', () => {
      deadlineAborted = true
      // Resolve instead of rejecting so the connectivity owner is not part of
      // this transport-deadline test.
      resolve(new Response('[]', {
        status: 499,
        headers: { 'Content-Type': 'application/json' },
      }))
    }, { once: true })
  })

  try {
    await assert.rejects(
      chatQueries.list.fetch({ timeoutMs: 5 }),
      /chats fetch failed: 499/,
    )
    assert.equal(deadlineAborted, true)
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('a created chat replaces a duplicate cache row', () => {
  const result = addCreatedChatToList([
    { id: 'same', title: 'stale', pinned_at: null },
  ], {
    id: 'same', title: 'Fresh', has_messages: true, messages: [{ role: 'user' }],
  })

  assert.equal(result.length, 1)
  assert.equal(result[0].title, 'Fresh')
  assert.equal(result[0].has_messages, true)
})

test('a stale post-create list cannot hide the protected chat row', () => {
  const guards = new Map()
  const created = {
    id: 'new', title: 'New chat', pinned_at: null, has_messages: false,
  }
  rememberCreatedChat(guards, created, { now: 1000, guardMs: 30_000 })

  const stale = mergeChatListWithCreatedGuards([
    { id: 'older', title: 'Older', pinned_at: null },
  ], guards, { now: 2000 })
  assert.deepEqual(stale.map(chat => chat.id), ['new', 'older'])

  const confirmed = mergeChatListWithCreatedGuards([
    { id: 'new', title: 'Server title', pinned_at: null, has_messages: true },
    { id: 'older', title: 'Older', pinned_at: null },
  ], guards, { now: 3000 })
  assert.equal(confirmed[0].title, 'Server title')

  const secondFallback = mergeChatListWithCreatedGuards([
    { id: 'older', title: 'Older', pinned_at: null },
  ], guards, { now: 4000 })
  assert.equal(secondFallback[0].title, 'Server title')

  const expired = mergeChatListWithCreatedGuards([
    { id: 'older', title: 'Older', pinned_at: null },
  ], guards, { now: 31_001 })
  assert.deepEqual(expired.map(chat => chat.id), ['older'])
  assert.equal(guards.size, 0)
})

test('detail verdicts update or retire the protected create row', () => {
  const guards = new Map()
  const created = {
    id: 'new', title: 'New chat', pinned_at: null, has_messages: false,
  }
  rememberCreatedChat(guards, created, { now: 1000, guardMs: 30_000 })

  reconcileCreatedChatGuard(guards, 'new', 'occupied')
  const occupiedFallback = mergeChatListWithCreatedGuards([], guards, {
    now: 2000,
  })
  assert.equal(occupiedFallback[0].has_messages, true)

  reconcileCreatedChatGuard(guards, 'new', 'missing')
  const missingFallback = mergeChatListWithCreatedGuards([], guards, {
    now: 3000,
  })
  assert.deepEqual(missingFallback, [])
  assert.equal(guards.size, 0)
})

test('stale-present rows cannot downgrade an occupied or newer guard', () => {
  const guards = new Map()
  rememberCreatedChat(guards, {
    id: 'new',
    title: 'Created title',
    pinned_at: null,
    has_messages: false,
    updated_at: '2026-07-22T00:00:02Z',
  }, { now: 1000, guardMs: 30_000 })
  reconcileCreatedChatGuard(guards, 'new', 'occupied')

  const stalePresent = mergeChatListWithCreatedGuards([{
    id: 'new',
    title: 'Older cached title',
    pinned_at: null,
    has_messages: false,
    updated_at: '2026-07-22T00:00:01Z',
  }], guards, { now: 2000 })
  assert.equal(stalePresent[0].title, 'Created title')
  assert.equal(stalePresent[0].has_messages, true)

  const newerConfirmed = mergeChatListWithCreatedGuards([{
    id: 'new',
    title: 'Server title',
    pinned_at: null,
    has_messages: true,
    updated_at: '2026-07-22T00:00:03Z',
  }], guards, { now: 3000 })
  assert.equal(newerConfirmed[0].title, 'Server title')
  assert.equal(newerConfirmed[0].has_messages, true)

  const secondStalePresent = mergeChatListWithCreatedGuards([{
    id: 'new',
    title: 'Older cached title',
    pinned_at: null,
    has_messages: false,
    updated_at: '2026-07-22T00:00:01Z',
  }], guards, { now: 4000 })
  assert.equal(secondStalePresent[0].title, 'Server title')
  assert.equal(secondStalePresent[0].has_messages, true)
})

test('a chat New Chat is still creating is never a deletion-probe target', () => {
  const allocating = { chatId: 'abc', materialized: false }
  assert.equal(newChatIsAllocating(allocating, 'abc'), true)
  // Once the row exists it is an ordinary chat again: a real deletion elsewhere
  // must still close it.
  assert.equal(newChatIsAllocating({ ...allocating, materialized: true }, 'abc'), false)
  assert.equal(newChatIsAllocating(allocating, 'other'), false)
  assert.equal(newChatIsAllocating(null, 'abc'), false)
  assert.equal(newChatIsAllocating(allocating, null), false)
})

test('the restore deletion probe defers to New Chat before probing and before closing', () => {
  const start = shellSource.indexOf('if (knownExistingOffListChatIdsRef.current.has(prev))')
  const effect = shellSource.slice(start, shellSource.indexOf("reason: 'deleted',", start))
  const guardBeforeProbe = effect.indexOf('newChatIsAllocating(newChatPresentationRef.current, prev)')
  const probe = effect.indexOf('probeDeletion(')
  const guardAfterProbe = effect.indexOf('newChatIsAllocating(newChatPresentationRef.current, probedChatId)')
  const close = effect.indexOf("type: 'CLOSE_TAB'")
  assert.ok(guardBeforeProbe >= 0 && guardBeforeProbe < probe)
  assert.ok(probe < guardAfterProbe && guardAfterProbe < close)
})

const pickOf = model => ({ provider: 'codex', agent_settings_json: { model } })
const savedPick = pick => Response.json({
  provider: pick.provider, agent_settings_json: pick.agent_settings_json, effective: pick.agent_settings_json,
})

test('a model picked before the chat row exists becomes the created chat, last pick winning', async () => {
  const created = { ...empty('early-pick'), detail: { provider: 'claude', messages: [] } }
  let choice = pickOf('first')
  const saves = []
  const chat = await withNewChatChoice(created, () => choice, async pick => {
    saves.push(pick.agent_settings_json.model)
    // Another tap lands while the first pick is being saved.
    if (saves.length === 1) choice = pickOf('second')
    return savedPick(pick)
  })
  assert.deepEqual(saves, ['first', 'second'])
  assert.equal(chat.provider, 'codex')
  assert.deepEqual(chat.detail.effective_agent_settings, { model: 'second' })
  assert.deepEqual(chat.detail.messages, [])
})

test('creating a chat without a pick saves nothing', async () => {
  const created = empty('no-pick')
  assert.equal(await withNewChatChoice(created, () => null, () => assert.fail('saved')), created)
})

test('only 409 and 422 refuse a pick; sign-in, timeout, rate and server errors keep it', async () => {
  const choice = pickOf('gone')
  const failWith = status => withNewChatChoice(
    empty('refused'), () => choice, async () => new Response('', { status }),
  )
  for (const status of [409, 422]) await assert.rejects(failWith(status), { refused: true })
  for (const status of [401, 408, 429, 500, 503]) {
    await assert.rejects(failWith(status), { refused: false })
  }
})

test('refusing a pick the owner has already replaced saves the newer one instead', async () => {
  let choice = pickOf('first')
  const chat = await withNewChatChoice(empty('superseded'), () => choice, async pick => {
    if (pick.agent_settings_json.model !== 'first') return savedPick(pick)
    choice = pickOf('second')
    return new Response('', { status: 409 })
  })
  assert.deepEqual(chat.detail.effective_agent_settings, { model: 'second' })
})

test('a pick survives a reload, a status change and an id rotation with its creation', () => {
  const storage = new MemoryStorage()
  const first = '99999999-9999-4999-8999-999999999999'
  const rotated = '88888888-8888-4888-8888-888888888888'
  const choice = pickOf('early')

  let intent = nextNewChatIntent(null, { chatId: first, status: 'allocating' })
  intent = nextNewChatIntent(intent, { ...intent, choice })
  writeNewChatIntent(intent, storage)
  intent = readNewChatIntent(storage)
  assert.deepEqual(intent.choice, choice)

  intent = nextNewChatIntent(intent, { chatId: first, status: 'failed' })
  intent = nextNewChatIntent(intent, { chatId: rotated, status: 'allocating', replaces: first })
  assert.deepEqual(intent, { chatId: rotated, status: 'allocating', choice })
})

test('a pick never reaches another New Chat or outlives the created chat', () => {
  const previous = { chatId: 'mine', status: 'failed', choice: pickOf('early') }
  assert.deepEqual(
    nextNewChatIntent(previous, { chatId: 'other', status: 'allocating' }),
    { chatId: 'other', status: 'allocating' },
  )
  assert.deepEqual(
    nextNewChatIntent(previous, { chatId: 'mine', status: 'materialized' }),
    { chatId: 'mine', status: 'materialized' },
  )
  assert.deepEqual(
    nextNewChatIntent(previous, { chatId: 'mine', status: 'failed', choice: null }),
    { chatId: 'mine', status: 'failed' },
  )
})
