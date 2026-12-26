import { test } from 'node:test'
import assert from 'node:assert/strict'

import { createCapabilityHost } from '../capabilityHost.js'
import { builtInCapabilityProviders } from '../capabilityProviders.js'
import {
  ANSWERED, DISMISSED, NOT_FOUND, OWNER_REQUEST_ANSWER, REFUSED,
  createOwnerRequestAnswerProvider, createOwnerRequestAnswerSlot, ownerRequestOffer, shellUserActivation,
} from '../ownerRequestAnswer.js'
import { makeCapabilities } from '../../runtime/capabilities.js'

// `chat.owner-requests.answer`: the app's tap asks the owner's own shell to
// show another chat's open request on that chat's card; only the owner's tap
// there answers, and the app hears back only how the sheet ended.

const decide = {
  id: 'req-decide', key: 'ship', kind: 'question', revision: 2, prompt: 'Ship it today?',
  options: [{ id: '0', label: 'Ship today (recommended)' }, { id: '1', label: 'Wait' }],
}
const approve = {
  id: 'req-approve', key: 'merge', kind: 'approval', revision: 1, prompt: 'Merge the PR?',
  action_key: 'github:x:merge', options: [{ id: '0', label: 'Merge' }, { id: '1', label: 'Not now' }],
}
const restart = { id: 'req-restart', key: 'restart', kind: 'restart', revision: 1, prompt: 'Restart?', options: [] }
const secret = { id: 'req-secret', key: 'mail', kind: 'secret', revision: 1, prompt: 'Mail key', state: { status: 'pending' } }
const chat = { id: 'chat-1', title: 'Release prep', owner_requests: [decide, approve, restart, secret] }

const DECLARED = { version: 1, kind: 'invoke', lifecycle: 'active_frame', limits: {} }
const tick = () => new Promise(resolve => setTimeout(resolve, 0))

// The shell's capability host around the provider. `sheets` lists every sheet
// presented (with its `finish` and whether it was taken down); `reads` every
// chat the provider read; `replies` every message the frame received.
// `slot` is the shell document's one answer sheet, shared by its app panes.
function shell({
  ownerShell = true, activation = true, chats = { 'chat-1': chat }, failRead = false, declared = true,
  slot = createOwnerRequestAnswerSlot(),
} = {}) {
  const sheets = []
  const reads = []
  const replies = []
  const provider = createOwnerRequestAnswerProvider({
    isOwnerShell: () => ownerShell,
    hasUserActivation: () => activation,
    readChat: async chatId => {
      reads.push(chatId)
      if (failRead) throw new Error('offline')
      return chats[chatId] ?? null
    },
    present(offer, finish) {
      const sheet = { offer, finish, takenDown: false }
      sheets.push(sheet)
      return () => { sheet.takenDown = true }
    },
    slot,
  })
  const frame = { id: 'frame' }
  const host = createCapabilityHost({
    providers: { [OWNER_REQUEST_ANSWER]: provider },
    getDeclaration: name => (declared && name === OWNER_REQUEST_ANSWER ? DECLARED : null),
    isActive: () => true,
    send: (_target, message) => replies.push(message),
  })
  let next = 0
  const ask = (input, version = 1) => {
    const requestId = `req-${next += 1}`
    host.handle(frame, { type: 'moebius:capability-open', requestId, capability: OWNER_REQUEST_ANSWER, version, input })
    return requestId
  }
  const reply = requestId => replies.find(message => message.requestId === requestId)
  return { host, frame, sheets, reads, replies, ask, reply }
}

test('the owner answering on the shown card resolves only the outcome, never the request', async () => {
  const view = shell()
  const id = view.ask({ chatId: 'chat-1', requestId: 'req-decide', revision: 2, suggested: 'Wait' })
  await tick()
  assert.equal(view.sheets.length, 1)
  assert.deepEqual(view.sheets[0].offer, {
    chatId: 'chat-1', chatTitle: 'Release prep', request: decide, stale: false, suggested: 'Wait',
  })
  // Nothing reached the app while the sheet waits for the owner.
  assert.equal(view.reply(id), undefined)
  view.sheets[0].finish(ANSWERED)
  view.sheets[0].finish(DISMISSED)
  assert.deepEqual(view.replies, [{
    type: 'moebius:capability-result', requestId: id, capability: OWNER_REQUEST_ANSWER, value: { outcome: 'answered' },
  }])
})

test('closing the sheet without answering is dismissed; an approval is offered the same way', async () => {
  const view = shell()
  const id = view.ask({ chatId: 'chat-1', requestId: 'req-approve' })
  await tick()
  assert.equal(view.sheets[0].offer.request, approve)
  assert.equal(view.sheets[0].offer.suggested, null)
  view.sheets[0].finish(DISMISSED)
  assert.deepEqual(view.reply(id).value, { outcome: 'dismissed' })
})

test('a request reworded since the app read it shows its current wording without the app’s suggestion', async () => {
  const view = shell()
  view.ask({ chatId: 'chat-1', requestId: 'req-decide', revision: 1, suggested: 'Wait' })
  await tick()
  assert.deepEqual(
    { stale: view.sheets[0].offer.stale, suggested: view.sheets[0].offer.suggested, revision: view.sheets[0].offer.request.revision },
    { stale: true, suggested: null, revision: 2 },
  )
})

test('restarts and secrets are refused, and missing chats or requests are not found, without a sheet', async () => {
  const view = shell({ chats: { 'chat-1': chat, 'chat-2': null } })
  const cases = [
    [{ chatId: 'chat-1', requestId: 'req-restart' }, REFUSED],
    [{ chatId: 'chat-1', requestId: 'req-secret' }, REFUSED],
    [{ chatId: 'chat-1', requestId: 'req-closed' }, NOT_FOUND],
    [{ chatId: 'chat-2', requestId: 'req-decide' }, NOT_FOUND],
  ]
  // One sheet at a time: each ask settles before the next.
  const ids = []
  for (const [input] of cases) {
    ids.push(view.ask(input))
    await tick()
  }
  assert.equal(view.sheets.length, 0)
  assert.deepEqual(ids.map(id => view.reply(id).value), cases.map(([, outcome]) => ({ outcome })))
})

test('outside the owner’s own shell, or without a live tap, nothing is read or shown', async () => {
  for (const [options, code] of [[{ ownerShell: false }, 'unavailable'], [{ activation: false }, 'denied']]) {
    const view = shell(options)
    const id = view.ask({ chatId: 'chat-1', requestId: 'req-decide' })
    await tick()
    assert.deepEqual([view.reads, view.sheets], [[], []])
    assert.equal(view.reply(id).type, 'moebius:capability-error')
    assert.equal(view.reply(id).code, code)
  }
  // A browser that cannot tell whether a tap is live does not block.
  const unknown = shell({ activation: null })
  unknown.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.equal(unknown.sheets.length, 1)
})

test('an undeclared capability, a wrong version, or malformed input never reaches the provider', async () => {
  const undeclared = shell({ declared: false })
  const undeclaredId = undeclared.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  const declared = shell()
  const versionId = declared.ask({ chatId: 'chat-1', requestId: 'req-decide' }, 2)
  const malformed = []
  for (const input of [
    { chatId: 'chat-1', requestId: 'req-decide', autoSubmit: true },
    { chatId: '../chat-1', requestId: 'req-decide' },
    { chatId: 'chat-1', requestId: '' },
    { chatId: 'chat-1', requestId: 'req-decide', revision: 0 },
    { chatId: 'chat-1', requestId: 'req-decide', suggested: '' },
  ]) {
    malformed.push(declared.ask(input))
    await tick()
  }
  assert.equal(undeclared.reply(undeclaredId).code, 'undeclared')
  assert.equal(declared.reply(versionId).code, 'version_mismatch')
  assert.deepEqual(malformed.map(id => declared.reply(id).code), malformed.map(() => 'invalid_request'))
  assert.deepEqual([undeclared.reads, declared.reads, declared.sheets], [[], [], []])
})

test('one sheet at a time, and hiding the app takes the sheet down as aborted', async () => {
  const view = shell()
  const first = view.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  const second = view.ask({ chatId: 'chat-1', requestId: 'req-approve' })
  await tick()
  assert.equal(view.reply(second).code, 'busy')
  view.host.deactivate()
  assert.equal(view.sheets[0].takenDown, true)
  assert.equal(view.reply(first).code, 'aborted')
  // A late tap on a sheet already taken down changes nothing.
  view.sheets[0].finish(ANSWERED)
  assert.equal(view.replies.filter(message => message.requestId === first).length, 1)
})

test('the sheet is the whole shell’s: another pane’s request is busy until it settles, and nothing is read for it', async () => {
  const slot = createOwnerRequestAnswerSlot()
  const left = shell({ slot })
  const right = shell({ slot })
  left.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  // Held before the first pane's read resolves, not only once its sheet shows.
  const early = right.ask({ chatId: 'chat-1', requestId: 'req-approve' })
  await tick()
  assert.equal(right.reply(early).code, 'busy')
  assert.deepEqual([right.reads, right.sheets.length, left.sheets.length], [[], 0, 1])
  left.sheets[0].finish(ANSWERED)
  // Settled: the other pane may show its own.
  right.ask({ chatId: 'chat-1', requestId: 'req-approve' })
  await tick()
  assert.equal(right.sheets.length, 1)
  const busy = left.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.equal(left.reply(busy).code, 'busy')
  // Aborted (the pane hidden) releases it too.
  right.host.deactivate()
  left.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.equal(left.sheets.length, 2)
})

test('the shell’s other sheets can tell the answer sheet is held, from the ask to its end, in any pane', async () => {
  const slot = createOwnerRequestAnswerSlot()
  const heard = []
  const stop = slot.subscribe(() => heard.push(slot.held()))
  const left = shell({ slot })
  // Held from the ask (before the chat is read: see the test above) while
  // the sheet shows.
  left.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.deepEqual([slot.held(), heard, left.sheets.length], [true, [true], 1])
  left.sheets[0].finish(DISMISSED)
  assert.deepEqual([slot.held(), heard], [false, [true, false]])
  // A request that ends without a sheet, and an abort, free it too.
  left.ask({ chatId: 'chat-1', requestId: 'req-closed' })
  await tick()
  left.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  left.host.deactivate()
  assert.deepEqual([slot.held(), heard], [false, [true, false, true, false, true, false]])
  stop()
  left.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.equal(slot.held(), true)
  assert.equal(heard.length, 6, 'an unsubscribed sheet hears nothing more')
})

test('a request that ends without a sheet (not found, refused, or an unreadable chat) leaves the shell’s sheet free', async () => {
  const slot = createOwnerRequestAnswerSlot()
  for (const [options, input] of [
    [{}, { chatId: 'chat-1', requestId: 'req-closed' }],
    [{}, { chatId: 'chat-1', requestId: 'req-secret' }],
    [{ failRead: true }, { chatId: 'chat-1', requestId: 'req-decide' }],
  ]) {
    shell({ ...options, slot }).ask(input)
    await tick()
  }
  const view = shell({ slot })
  view.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.equal(view.sheets.length, 1)
})

test('a chat read that fails says the shell could not read it, rather than not found', async () => {
  const view = shell({ failRead: true })
  const id = view.ask({ chatId: 'chat-1', requestId: 'req-decide' })
  await tick()
  assert.equal(view.reply(id).code, 'unavailable')
  assert.equal(view.sheets.length, 0)
})

test('canvases that are not the owner’s shell get the provider closed by default', async () => {
  const provider = builtInCapabilityProviders()[OWNER_REQUEST_ANSWER]
  assert.equal(provider.version, 1)
  assert.throws(() => provider.open({
    input: { chatId: 'chat-1', requestId: 'req-decide' },
    channel: { result() {}, error() {} },
  }), { code: 'unavailable' })
})

test('the request offered is the one by exact id; the shell’s own activation is the gesture check', () => {
  assert.deepEqual(ownerRequestOffer(chat, { requestId: 'req-decide', revision: 2 }), { request: decide, stale: false })
  assert.deepEqual(ownerRequestOffer({ owner_requests: 'nope' }, { requestId: 'req-decide' }), { outcome: NOT_FOUND })
  assert.equal(shellUserActivation({ userActivation: { isActive: true } }), true)
  assert.equal(shellUserActivation({ userActivation: { isActive: false } }), false)
  assert.equal(shellUserActivation({}), null)
})

test('the app’s window.mobius.capabilities.invoke resolves the sheet’s outcome end to end', async () => {
  const view = shell()
  const listeners = new Set()
  const frameWindow = {
    location: { origin: 'null' },
    addEventListener: (type, fn) => { if (type === 'message') listeners.add(fn) },
    removeEventListener: (type, fn) => listeners.delete(fn),
  }
  const parentWindow = {
    postMessage: data => view.host.handle(frameWindow, structuredClone(data)),
  }
  // The shell's replies reach the frame as messages from its parent.
  const host = createCapabilityHost({
    providers: { [OWNER_REQUEST_ANSWER]: createOwnerRequestAnswerProvider({
      isOwnerShell: () => true,
      hasUserActivation: () => true,
      readChat: async () => chat,
      present: (offer, finish) => { view.sheets.push({ offer, finish }); return () => {} },
      slot: createOwnerRequestAnswerSlot(),
    }) },
    getDeclaration: () => DECLARED,
    isActive: () => true,
    send: (_target, message) => {
      for (const fn of [...listeners]) fn({ data: message, source: parentWindow, origin: 'null' })
    },
  })
  view.host = host
  const capabilities = makeCapabilities({
    declarations: { [OWNER_REQUEST_ANSWER]: DECLARED }, hostWindow: parentWindow, selfWindow: frameWindow,
  })
  assert.equal(capabilities.available(OWNER_REQUEST_ANSWER, 1), true)
  const outcome = capabilities.invoke(OWNER_REQUEST_ANSWER, { chatId: 'chat-1', requestId: 'req-approve', revision: 1, suggested: 'Merge' })
  await tick()
  assert.deepEqual(view.sheets[0].offer.suggested, 'Merge')
  view.sheets[0].finish(ANSWERED)
  assert.deepEqual(await outcome, { outcome: 'answered' })
  capabilities._destroy?.()
})
