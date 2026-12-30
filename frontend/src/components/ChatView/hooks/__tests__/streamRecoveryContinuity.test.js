// Exercise the real stream hook at recovery boundaries without a live chat.
import { test, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { IDBFactory } from 'fake-indexeddb'
import { verifyConnectivity } from '../../../../lib/connectivityStore.js'
import { listIntents, outboxPrincipalKey } from '../../chatOutbox.js'
import { renderHook } from './react-hook-shim.mjs'
import useStreamConnection from '../../useStreamConnection.js'
import { writeStoredStreamSnapshot, readStoredStreamSnapshot, streamSnapshotKey } from '../../streamSnapshotCache.js'
import { deriveChatSurfaceOwners } from '../../../Shell/chatSurfaceModel.js'
import { BEFORE_SHELL_RELOAD_EVENT } from '../../../../lib/shellReloadEvents.js'

const original = Object.fromEntries(
  ['window', 'document', 'sessionStorage', 'fetch', 'localStorage', 'indexedDB'].map(key => [key, globalThis[key]]),
)
let hook

afterEach(() => {
  hook?.unmount()
  hook = null
  for (const [key, value] of Object.entries(original)) {
    if (value === undefined) delete globalThis[key]
    else globalThis[key] = value
  }
})

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

async function setup(callbacks = {}, initialItems = [{ type: 'text', content: 'The answer before interruption' }], initialAssistantId = 'assistant-a') {
  globalThis.window = Object.assign(new EventTarget(), { innerHeight: 800 })
  globalThis.document = Object.assign(new EventTarget(), { visibilityState: 'visible' })
  const values = new Map()
  globalThis.sessionStorage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  }
  writeStoredStreamSnapshot('a', {
    items: initialItems,
    assistantMessageId: initialAssistantId,
  })
  globalThis.fetch = async url => url === '/api/ready'
    ? Response.json({ ready: true, boot_id: 'recovery-fixture' })
    : new Response(null, { status: 204 })
  await verifyConnectivity()
  hook = renderHook(
    (chat, active) => useStreamConnection(chat, { ...callbacks, transportActive: active }),
    'a',
    true,
  )
  return hook
}

function visibleAnswer() {
  return hook.result.current.streamItems.map(item => item.content || '').join('')
}

test('stream hook mounts without secure-context crypto.randomUUID on HTTP LAN', async () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'crypto')
  Object.defineProperty(globalThis, 'crypto', { configurable: true, value: {} })
  try {
    await setup()
    assert.equal(visibleAnswer(), 'The answer before interruption')
    assert.equal(typeof hook.result.current.streamTurnOwnerRef.current, 'string')
  } finally {
    if (descriptor) Object.defineProperty(globalThis, 'crypto', descriptor)
    else delete globalThis.crypto
  }
})

test('terminal 204 retains the answer until the authoritative replacement commits', async () => {
  const detail = deferred()
  const requested = deferred()
  let ended = 0
  let settled = 0
  let persistedAnswer = ''
  await setup({
    onStreamEnd: () => { ended++ },
    onCatchUpSettled: () => { settled++ },
    onNeedsRefresh: async options => {
      requested.resolve(options)
      await detail.promise
      assert.equal(visibleAnswer(), 'The answer before interruption')
      // Mirrors fetchMessages' synchronous commit boundary: install durable
      // content first, then retire its live projection before yielding.
      persistedAnswer = 'The completed answer'
      options.onReconciled({ running: false })
      assert.equal(persistedAnswer + visibleAnswer(), 'The completed answer')
      return { running: false }
    },
  })
  const reconnect = hook.result.current.connectToStream(true)
  const options = await requested.promise
  assert.equal(options.authoritative, true)
  assert.equal(options.terminal204, true)
  assert.equal(visibleAnswer(), 'The answer before interruption')
  assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-a')
  assert.equal(ended, 0)
  assert.equal(settled, 0)
  assert.equal(readStoredStreamSnapshot('a').items.length, 1)
  detail.resolve()
  await reconnect
  assert.equal(visibleAnswer(), '')
  assert.equal(hook.result.current.streamAssistantMessageId, null)
  assert.equal(readStoredStreamSnapshot('a').items.length, 0)
  assert.equal(ended, 0, 'absence of broadcast must not fabricate normal turn completion')
  assert.equal(settled, 1)
  assert.equal(hook.result.current.catchUpCommitSeq, 1)
})

for (const failure of ['null', 'rejected']) {
  test(`terminal 204 with ${failure} detail retains the answer and offers existing Retry`, async () => {
    let ended = 0
    await setup({
      onStreamEnd: () => { ended++ },
      onNeedsRefresh: () => failure === 'null'
        ? null
        : Promise.reject(new Error('detail unavailable')),
    })
    await hook.result.current.connectToStream(true)
    assert.equal(visibleAnswer(), 'The answer before interruption')
    assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-a')
    assert.equal(readStoredStreamSnapshot('a').items.length, 1)
    assert.equal(hook.result.current.connectionError, 'disconnected')
    assert.equal(ended, 0)
    assert.equal(hook.result.current.catchUpCommitSeq, 0)
  })
}

test('obsolete terminal detail cannot retire a successor connection or settle its catchup', async () => {
  const requested = deferred()
  const detail = deferred()
  let settled = 0
  await setup({
    onCatchUpSettled: () => { settled++ },
    onNeedsRefresh: async options => {
      requested.resolve(options)
      await detail.promise
      options.onReconciled({ running: false })
    },
  })
  const reconnect = hook.result.current.connectToStream(true)
  const old = await requested.promise
  hook.result.current.disconnect()
  assert.equal(old.isCurrent(), false)
  detail.resolve()
  await reconnect
  assert.equal(visibleAnswer(), 'The answer before interruption')
  assert.equal(settled, 0)
  assert.equal(hook.result.current.catchUpCommitSeq, 0)
})

test('switching chats while terminal detail loads cannot leak or remove another chat answer', async () => {
  const requested = deferred()
  const detail = deferred()
  await setup({
    onNeedsRefresh: async options => {
      requested.resolve(options)
      await detail.promise
      options.onReconciled({ running: false })
    },
  })
  writeStoredStreamSnapshot('b', {
    items: [{ type: 'text', content: 'Different chat' }],
    assistantMessageId: 'assistant-b',
  })
  const reconnect = hook.result.current.connectToStream(true)
  await requested.promise
  hook.rerender('b')
  detail.resolve()
  await reconnect
  assert.equal(visibleAnswer(), 'Different chat')
  assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-b')
})

test('manual Resume does not clear the answer while acknowledgement or catchup is pending', async () => {
  await setup()
  const accepted = deferred()
  const catchup = deferred()
  const getRequested = deferred()
  globalThis.fetch = async (_url, options) => {
    if (options.method === 'POST') return accepted.promise
    getRequested.resolve()
    return catchup.promise
  }
  const resumed = hook.result.current.sendMessage('continue', undefined, { continuation: 'manual' })
  assert.equal(visibleAnswer(), 'The answer before interruption')
  assert.equal(hook.result.current.isStreaming, false, 'no optimistic Resume acknowledgement')
  accepted.resolve(Response.json({ status: 'started' }))
  await resumed
  await getRequested.promise
  assert.equal(visibleAnswer(), 'The answer before interruption')
  assert.equal(hook.result.current.isStreaming, true)
  hook.result.current.disconnect()
  catchup.resolve(new Response(null, { status: 204 }))
})

test('an empty Send that the server queues behind other work starts no stream', async () => {
  await setup()
  let posted
  globalThis.fetch = async (_url, options) => {
    posted = JSON.parse(options.body)
    return Response.json({ status: 'queued', running: false }, { status: 202 })
  }
  const result = await hook.result.current.sendMessage('', undefined, { continuation: 'queue' })
  assert.equal(posted.continuation, 'queue')
  assert.equal(result.status, 'queued')
  assert.equal(hook.result.current.isStreaming, false, 'nothing runs until the queue drains')
  assert.equal(visibleAnswer(), 'The answer before interruption')
})

for (const running of [false, true]) {
  test(`a send from an idle view that only joins the queue ${running ? 'attaches to the turn that runs' : 'leaves nothing running'}`, async () => {
    await setup()
    const streamRequested = deferred()
    const stream = deferred()
    globalThis.fetch = async (_url, options) => {
      if (options.method === 'POST') return Response.json({ status: 'queued', running }, { status: 202 })
      streamRequested.resolve()
      return stream.promise
    }
    const result = await hook.result.current.sendMessage('also check X')
    assert.equal(result.status, 'queued')
    assert.equal(hook.result.current.isStreaming, running)
    if (running) await streamRequested.promise
    hook.result.current.disconnect()
    stream.resolve(new Response(null, { status: 204 }))
  })
}

for (const [action, options] of [
  ['manual Resume', { continuation: 'manual' }],
  ['answer', { answers: { question: 'Yes' } }],
  ['force steer', { forceSteer: true }],
  ['direct steer', { directSteer: true }],
]) {
test(`rejected ${action} leaves unrelated active stream ownership intact`, async () => {
  await setup()
  const stream = deferred()
  const streamRequested = deferred()
  globalThis.fetch = async (_url, options) => {
    if (options.method === 'POST') return Response.json({ detail: 'Not resumable' }, { status: 409 })
    streamRequested.resolve()
    return stream.promise
  }
  hook.result.current.retry()
  await streamRequested.promise
  assert.equal(hook.result.current.isStreaming, true)
  await assert.rejects(
    hook.result.current.sendMessage('continue', undefined, options),
  )
  assert.equal(hook.result.current.isStreaming, true)
  assert.equal(visibleAnswer(), 'The answer before interruption')
  hook.result.current.disconnect()
  stream.resolve(new Response(null, { status: 204 }))
})
}

test('failed terminal detail can retry into an atomic authoritative replacement', async () => {
  let fail = true
  await setup({
    onNeedsRefresh: options => {
      if (fail) return null
      options.onReconciled({ running: false })
      return { running: false }
    },
  })
  await hook.result.current.connectToStream(true)
  assert.equal(visibleAnswer(), 'The answer before interruption')
  assert.equal(hook.result.current.connectionError, 'disconnected')
  fail = false
  await hook.result.current.connectToStream(true)
  assert.equal(visibleAnswer(), '')
  assert.equal(hook.result.current.connectionError, null)
  assert.equal(hook.result.current.isStreaming, false)
})

test('manual Resume waits for complete server catchup before replacing the prior answer', async () => {
  const settled = deferred()
  await setup({ onCatchUpSettled: () => settled.resolve() })
  let wire
  const stream = new ReadableStream({ start(controller) { wire = controller } })
  globalThis.fetch = async (_url, options) => {
    if (options.method !== 'POST') return new Response(stream)
    assert.equal(JSON.parse(options.body).resume_run_id, 'interrupted-run')
    return Response.json({ status: 'started' })
  }
  await hook.result.current.sendMessage('continue', undefined, {
    continuation: 'manual', resumeRunId: 'interrupted-run',
  })
  assert.equal(visibleAnswer(), 'The answer before interruption')
  const encoder = new TextEncoder()
  wire.enqueue(encoder.encode('data: ' + JSON.stringify({
    type: 'stream_snapshot', items: [{ type: 'text', content: 'Resumed answer' }],
    assistant_message_id: 'assistant-resumed',
  }) + '\n'))
  // Give the actual reader its snapshot; only catch_up_done can publish it.
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(visibleAnswer(), 'The answer before interruption')
  wire.enqueue(encoder.encode('data: {"type":"catch_up_done"}\n'))
  await settled.promise
  assert.equal(visibleAnswer(), 'Resumed answer')
  assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-resumed')
  hook.result.current.disconnect()
  wire.close()
})

test('late read failure from a replaced stream cannot mark the new connection disconnected', async () => {
  await setup()
  const read = deferred()
  const reading = deferred()
  globalThis.fetch = async () => ({
    status: 200, ok: true,
    body: { getReader: () => ({ read: () => { reading.resolve(); return read.promise } }) },
  })
  const oldConnection = hook.result.current.connectToStream(true)
  await reading.promise
  hook.result.current.disconnect()
  read.reject(new Error('old socket failed after its replacement'))
  await oldConnection
  assert.equal(hook.result.current.connectionError, null)
  assert.equal(visibleAnswer(), 'The answer before interruption')
})

for (const [action, sendOptions] of [
  ['Resume', { continuation: 'manual', resumeRunId: 'interrupted-a' }],
  ['queued follow-up', { queueOnly: true }],
  ['ordinary send', {}],
]) {
  test(`late ${action} acknowledgement cannot attach another chat`, async () => {
    await setup()
    const accepted = deferred()
    const posted = deferred()
    const calls = []
    globalThis.fetch = async (url, options) => {
      calls.push(url)
      assert.equal(options.method, 'POST', 'obsolete acknowledgement must not attach a stream')
      posted.resolve()
      return accepted.promise
    }
    const sending = hook.result.current.sendMessage('message for A', undefined, sendOptions)
    await posted.promise
    writeStoredStreamSnapshot('b', {
      items: [{ type: 'text', content: 'Another chat answer' }],
      assistantMessageId: 'assistant-b',
    })
    hook.rerender('b')
    accepted.resolve(Response.json({ status: 'started' }))
    await sending
    assert.deepEqual(calls, ['/api/chats/a/messages'])
    assert.equal(visibleAnswer(), 'Another chat answer')
    assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-b')
  })
}

test('unmount during Resume acknowledgement does not reconnect a dead view', async () => {
  await setup()
  const accepted = deferred()
  const posted = deferred()
  const calls = []
  globalThis.fetch = async (url, options) => {
    calls.push(url)
    assert.equal(options.method, 'POST')
    posted.resolve()
    return accepted.promise
  }
  const sending = hook.result.current.sendMessage('continue', undefined, {
    continuation: 'manual', resumeRunId: 'interrupted-a',
  })
  await posted.promise
  hook.unmount()
  accepted.resolve(Response.json({ status: 'started' }))
  await sending
  assert.deepEqual(calls, ['/api/chats/a/messages'])
})


for (const [targetName, target, wireTarget] of [
  ['Run', { resumeRunId: 'interrupted-a' }, { resume_run_id: 'interrupted-a' }],
  ['Storage override', { resumeRunId: 'interrupted-a', allowLowStorage: true }, { resume_run_id: 'interrupted-a', allow_low_storage: true }],
  ['Goal', { resumeGoalId: 'held-goal', resumeGoalRevision: 7 }, { resume_goal_id: 'held-goal', resume_goal_revision: 7 }],
]) {
  test(`${targetName} chat switches during durable intent registration keep POST and retirement bound to the original chat`, async () => {
    await setup()
    globalThis.indexedDB = new IDBFactory()
    const token = `stub.${Buffer.from(JSON.stringify({ sub: 'test-owner', epoch: 1 })).toString('base64url')}.stub`
    globalThis.localStorage = { getItem: () => token }
    const accepted = deferred()
    const posted = deferred()
    let path, postedBody
    globalThis.fetch = async (url, options) => {
      path = url
      postedBody = JSON.parse(options.body)
      assert.equal(options.method, 'POST')
      posted.resolve()
      return accepted.promise
    }
    const sending = hook.result.current.sendMessage('continue', undefined, {
      cid: 'resume-original-chat', continuation: 'manual', ...target,
    })
    // enqueueIntent has not yielded back yet: the view switches before the
    // durable write finishes and before HTTP begins.
    hook.rerender('b')
    await posted.promise
    const principal = outboxPrincipalKey(token)
    const pending = await listIntents(principal)
    assert.equal(path, '/api/chats/a/messages')
    assert.equal(pending.length, 1)
    for (const [key, value] of Object.entries(wireTarget)) assert.equal(postedBody[key], value)
    assert.equal(pending[0].chatId, 'a')
    for (const [key, value] of Object.entries(wireTarget)) assert.equal(pending[0].body[key], value)
    assert.equal(pending[0].body[targetName === 'Goal' ? 'resume_run_id' : 'resume_goal_id'], undefined)
    accepted.resolve(Response.json({ status: 'started' }))
    await sending
    assert.deepEqual(await listIntents(principal), [], 'accepted intent retires in its original chat')
  })

}

for (const order of ['visible-online', 'online-visible']) {
  test(`wake ${order} and runtime attachment share a pending replacement`, async () => {
    await setup()
    const requests = []
    const firstRead = deferred()
    globalThis.fetch = async (url, options) => {
      requests.push(options.signal)
      if (requests.length > 1) return new Promise((resolve, reject) => {
        options.signal.addEventListener('abort', () => reject(
          Object.assign(new Error('aborted'), { name: 'AbortError' }),
        ), { once: true })
      })
      return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode('data: {"type":"catch_up_done"}\n\n'))
        options.signal.addEventListener('abort', () => controller.close(), { once: true })
        firstRead.resolve()
      } }), { status: 200 })
    }
    void hook.result.current.connectToStream(true)
    await firstRead.promise
    await Promise.resolve()
    const originalNow = Date.now
    try {
      let now = originalNow()
      Date.now = () => now
      document.visibilityState = 'hidden'
      document.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event('offline'))
      now += 16000
      const visible = () => {
        document.visibilityState = 'visible'
        document.dispatchEvent(new Event('visibilitychange'))
      }
      const online = () => window.dispatchEvent(new Event('online'))
      if (order === 'visible-online') { visible(); online() }
      else { online(); visible() }
      void hook.result.current.connectToStream(true)
      assert.equal(requests.length, 2, 'one old stream and one replacement, not a third GET')
      assert.equal(requests[0].aborted, true)
      assert.equal(requests[1].aborted, false, 'wake signals must not abort the new GET')
      hook.result.current.disconnect({ clearStreaming: true })
      window.dispatchEvent(new Event('online'))
      assert.equal(requests.length, 2, 'Stop must retain ownership over later wake signals')
    } finally { Date.now = originalNow }
  })
}

test('parked same-chat owner stays detached on wake while its painted twin can attach on reveal', async () => {
  const owners = deriveChatSurfaceOwners({
    workspace: {
      singleScreen: { kind: 'chat', id: 'a' },
      panes: { left: { activeTabKey: 'chat:a', tabs: [{ kind: 'chat', id: 'a' }] } },
    },
    baseProjection: { visibleLeaves: ['left'] },
    projection: { visibleLeaves: ['left'] },
  })
  assert.equal(owners.filter(owner => owner.chatId === 'a').length, 2)
  await setup()
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push(options.signal)
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"catch_up_done"}\n\n'))
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await Promise.resolve()
  assert.equal(requests.length, 1)
  // Shell retains a second owner for the same chat in the parked world. Its
  // ChatView activation cleanup aborts, but the hook stays mounted.
  hook.rerender('a', false)
  hook.result.current.disconnect()
  assert.equal(requests[0].aborted, true)
  document.visibilityState = 'hidden'
  document.dispatchEvent(new Event('visibilitychange'))
  window.dispatchEvent(new Event('offline'))
  document.visibilityState = 'visible'
  document.dispatchEvent(new Event('visibilitychange'))
  window.dispatchEvent(new Event('online'))
  void hook.result.current.connectToStream(true) // stale manual attachment
  hook.result.current.retry() // an old visible control's intent is not a pane owner
  assert.equal(requests.length, 1, 'hidden owner must not claim a second socket')
  assert.equal(visibleAnswer(), 'The answer before interruption', 'last-good content survives')
  hook.rerender('a', true)
  void hook.result.current.connectToStream(true) // versioned activation handshake
  assert.equal(requests.length, 2)
  hook.result.current.disconnect({ clearStreaming: true })
  window.dispatchEvent(new Event('online'))
  assert.equal(requests.length, 2, 'Stop remains terminal after reveal')
})

test('hidden owner retains answered question through gated wake and reveal catch-up', async () => {
  const question = { type: 'question', question_id: 'q1', questions: [{ question: 'Continue?' }] }
  await setup({}, [question])
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push(options.signal)
    return new Response(new ReadableStream({ start(controller) {
      if (requests.length === 2) {
        const send = event => controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`))
        send({ type: 'stream_snapshot', items: [question], assistant_message_id: 'assistant-a' })
        send({ type: 'catch_up_done' })
      }
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await Promise.resolve()
  hook.result.current.patchQuestionAnswers('q1', { 'Continue?': 'Yes' }, { answer_turn: 'none' })
  hook.rerender('a', false)
  hook.result.current.disconnect()
  window.dispatchEvent(new Event('online'))
  assert.equal(requests.length, 1)
  assert.deepEqual(hook.result.current.streamItems[0].answers, { 'Continue?': 'Yes' })
  hook.rerender('a', true)
  void hook.result.current.connectToStream(true)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(requests.length, 2)
  assert.deepEqual(hook.result.current.streamItems[0].answers, { 'Continue?': 'Yes' })
})

test('a turn finished while parked is retired by authoritative reveal, not hidden wake', async () => {
  let reconciled = 0
  await setup({ onNeedsRefresh: options => {
    reconciled++
    options.onReconciled({ running: false })
    return { running: false }
  } })
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push(options.signal)
    if (requests.length > 1) return new Response(null, { status: 204 })
    return new Response(new ReadableStream({ start(controller) {
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await Promise.resolve()
  hook.rerender('a', false)
  hook.result.current.disconnect()
  document.visibilityState = 'hidden'
  document.dispatchEvent(new Event('visibilitychange'))
  document.visibilityState = 'visible'
  document.dispatchEvent(new Event('visibilitychange'))
  assert.equal(requests.length, 1)
  hook.rerender('a', true)
  await hook.result.current.connectToStream(true)
  assert.equal(requests.length, 2)
  assert.equal(reconciled, 1)
  assert.equal(hook.result.current.isStreaming, false)
  window.dispatchEvent(new Event('online'))
  assert.equal(requests.length, 2)
})

test('server recovery leaves a hidden owner detached until its reveal reattaches', async () => {
  await setup()
  let ready = true
  let streamUp = false
  const requests = []
  globalThis.fetch = async (url, options) => {
    if (url === '/api/ready') return Response.json({ ready, boot_id: 'recovery-fixture' })
    requests.push(options.signal)
    if (!streamUp) throw new TypeError('network down')
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"catch_up_done"}\n\n'))
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(hook.result.current.connectionError, 'retrying')
  hook.rerender('a', false)
  hook.result.current.disconnect()
  // The server goes away and returns while this owner is parked.
  ready = false
  await verifyConnectivity()
  ready = true
  streamUp = true
  await verifyConnectivity()
  assert.equal(requests.length, 1, 'recovery must not attach a hidden owner')
  assert.equal(hook.result.current.isStreaming, false, 'no live state without a transport')
  assert.equal(hook.result.current.connectionError, 'retrying')
  assert.equal(visibleAnswer(), 'The answer before interruption')
  hook.rerender('a', true)
  void hook.result.current.connectToStream(true) // versioned activation handshake
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(requests.length, 2)
  assert.equal(requests[1].aborted, false)
  assert.equal(hook.result.current.connectionError, null)
})

// The painted owner of chat `a` attaches and receives a newer frame than the
// stored one both owners mounted with.
async function attachNewerFrame(owner) {
  const settled = deferred()
  owner.onSettled = () => settled.resolve()
  globalThis.fetch = async (_url, options) => new Response(new ReadableStream({ start(controller) {
    const send = event => controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`))
    send({ type: 'stream_snapshot', items: [{ type: 'text', content: 'Newer live answer' }], assistant_message_id: 'assistant-a' })
    send({ type: 'catch_up_done' })
    options.signal.addEventListener('abort', () => controller.close(), { once: true })
  } }), { status: 200 })
  void owner.current().connectToStream(true)
  await settled.promise
}
const storedAnswer = () => readStoredStreamSnapshot('a').items.map(item => item.content).join('')
const text = items => items.map(item => item.content || '').join('')

test('a parked same-chat twin cannot overwrite or resurrect the painted owner snapshot', async () => {
  await setup()
  hook.unmount()
  const painted = { onSettled: () => {}, current: () => hook.result.current.painted }
  // Shell's Standard and Builder worlds each retain an owner of chat `a`; the
  // React tree order registers the painted owner's listeners first.
  hook = renderHook(active => ({
    painted: useStreamConnection('a', { transportActive: active, onCatchUpSettled: () => painted.onSettled() }),
    parked: useStreamConnection('a', { transportActive: !active }),
  }), true)
  await attachNewerFrame(painted)
  assert.equal(text(hook.result.current.painted.streamItems), 'Newer live answer')
  assert.equal(text(hook.result.current.parked.streamItems), 'The answer before interruption')

  window.dispatchEvent(new Event('pagehide'))
  assert.equal(storedAnswer(), 'Newer live answer', 'pagehide keeps the painted frame')
  window.dispatchEvent(new Event(BEFORE_SHELL_RELOAD_EVENT))
  assert.equal(storedAnswer(), 'Newer live answer', 'Shell reload keeps the painted frame')
  document.visibilityState = 'hidden'
  document.dispatchEvent(new Event('visibilitychange'))
  assert.equal(storedAnswer(), 'Newer live answer', 'document hide keeps the painted frame')
  document.visibilityState = 'visible'

  // The painted owner's terminal boundary retires the cache; the parked twin's
  // frozen frame must not bring it back on any later lifecycle write.
  hook.result.current.painted.clearStreamItems()
  assert.equal(storedAnswer(), '')
  window.dispatchEvent(new Event('pagehide'))
  window.dispatchEvent(new Event(BEFORE_SHELL_RELOAD_EVENT))
  assert.equal(storedAnswer(), '', 'a cleared turn is not resurrected')
  hook.unmount()
  hook = null
  assert.equal(storedAnswer(), '', 'unmounting both owners does not resurrect it')
})

test('a twin that takes ownership cannot write its parked frame before catch-up', async () => {
  await setup()
  hook.unmount()
  const painted = { onSettled: () => {}, current: () => hook.result.current.painted }
  const parked = { onSettled: () => {}, current: () => hook.result.current.parked }
  hook = renderHook(active => ({
    painted: useStreamConnection('a', { transportActive: active, onCatchUpSettled: () => painted.onSettled() }),
    parked: useStreamConnection('a', { transportActive: !active, onCatchUpSettled: () => parked.onSettled() }),
  }), true)
  await attachNewerFrame(painted)
  hook.result.current.painted.clearStreamItems()
  assert.equal(storedAnswer(), '')

  // The other world is revealed: the twin owns the chat, but its frame is the
  // one it parked with, older than the boundary that cleared the cache.
  hook.rerender(false)
  assert.equal(text(hook.result.current.parked.streamItems), 'The answer before interruption')
  assert.equal(storedAnswer(), '', 'the outgoing owner hands off its cleared frame')
  window.dispatchEvent(new Event('pagehide'))
  window.dispatchEvent(new Event(BEFORE_SHELL_RELOAD_EVENT))
  document.visibilityState = 'hidden'
  document.dispatchEvent(new Event('visibilitychange'))
  document.visibilityState = 'visible'
  assert.equal(storedAnswer(), '', 'the parked frame is not authoritative yet')

  // Its own catch-up makes the frame authoritative; lifecycle writes resume.
  await attachNewerFrame(parked)
  assert.equal(text(hook.result.current.parked.streamItems), 'Newer live answer')
  hook.result.current.parked.disconnect()
  writeStoredStreamSnapshot('a', { items: [], assistantMessageId: null })
  window.dispatchEvent(new Event('pagehide'))
  assert.equal(storedAnswer(), 'Newer live answer', 'the caught-up owner persists again')
})

test('a hidden twin retiring its own stale frame leaves the painted owner cache intact', async () => {
  await setup()
  hook.unmount()
  const painted = { onSettled: () => {}, current: () => hook.result.current.painted }
  hook = renderHook(active => ({
    painted: useStreamConnection('a', { transportActive: active, onCatchUpSettled: () => painted.onSettled() }),
    parked: useStreamConnection('a', { transportActive: !active }),
  }), true)
  await attachNewerFrame(painted)
  window.dispatchEvent(new Event('pagehide'))
  assert.equal(storedAnswer(), 'Newer live answer')

  // ChatView's restored-question retirement runs in the hidden twin too: it
  // drops that owner's local frame without touching the shared cache.
  hook.result.current.parked.clearStreamItems()
  assert.deepEqual(hook.result.current.parked.streamItems, [])
  assert.equal(storedAnswer(), 'Newer live answer', 'hidden retirement keeps the painted cache')
  assert.equal(text(hook.result.current.painted.streamItems), 'Newer live answer')

  // The painted owner's own terminal clear still retires the shared cache.
  hook.result.current.painted.clearStreamItems()
  assert.equal(storedAnswer(), '')
})

test('a newly revealed twin shows the frame the outgoing owner handed over, before its own catch-up', async () => {
  await setup()
  hook.unmount()
  const painted = { onSettled: () => {}, current: () => hook.result.current.painted }
  hook = renderHook(active => ({
    painted: useStreamConnection('a', { transportActive: active, onCatchUpSettled: () => painted.onSettled() }),
    parked: useStreamConnection('a', { transportActive: !active }),
  }), true)
  await attachNewerFrame(painted)
  assert.equal(text(hook.result.current.parked.streamItems), 'The answer before interruption')

  hook.rerender(false)
  assert.equal(text(hook.result.current.parked.streamItems), 'Newer live answer')
  assert.equal(storedAnswer(), 'Newer live answer', 'the outgoing owner hands off its frame')
  window.dispatchEvent(new Event('pagehide'))
  assert.equal(storedAnswer(), 'Newer live answer')

  // The cache mirrors the frame it took, so a verdict on that frame speaks for
  // both: ChatView's restored-question retirement evicts it.
  hook.result.current.parked.retireStaleStreamFrame()
  assert.deepEqual(hook.result.current.parked.streamItems, [])
  assert.equal(storedAnswer(), '')
})

test('a twin revealed after the turn was cleared retires its parked frame without write authority', async () => {
  await setup()
  hook.unmount()
  hook = renderHook(active => ({
    painted: useStreamConnection('a', { transportActive: active }),
    parked: useStreamConnection('a', { transportActive: !active }),
  }), true)
  hook.result.current.painted.clearStreamItems()
  hook.rerender(false)
  assert.equal(text(hook.result.current.parked.streamItems), 'The answer before interruption', 'nothing was handed over')
  // A frame it did not take from the cache says nothing about the cache.
  writeStoredStreamSnapshot('a', { items: [{ type: 'text', content: 'Newer live answer' }], assistantMessageId: 'assistant-a' })
  hook.result.current.parked.retireStaleStreamFrame()
  assert.deepEqual(hook.result.current.parked.streamItems, [])
  assert.equal(storedAnswer(), 'Newer live answer', 'local retirement keeps the newer frame')
  window.dispatchEvent(new Event('pagehide'))
  assert.equal(storedAnswer(), 'Newer live answer', 'local retirement grants no write authority')

  // A confirmed Stop or terminal boundary still evicts through clearStreamItems.
  hook.result.current.parked.clearStreamItems()
  assert.equal(storedAnswer(), '', 'an authoritative boundary still evicts before catch-up')
})

test('an owner whose frame the cache mirrors still evicts when it retires a stale frame', async () => {
  const owner = { onSettled: () => {}, current: () => hook.result.current }
  await setup({ onCatchUpSettled: () => owner.onSettled() })
  await attachNewerFrame(owner)
  window.dispatchEvent(new Event('pagehide'))
  assert.equal(storedAnswer(), 'Newer live answer')
  hook.result.current.retireStaleStreamFrame()
  assert.deepEqual(hook.result.current.streamItems, [])
  assert.equal(storedAnswer(), '', 'the caught-up owner retires its own cached frame')
})

test('an owner that is hidden hands its newest frame to storage and keeps it', async () => {
  const owner = { onSettled: () => {}, current: () => hook.result.current }
  await setup({ onCatchUpSettled: () => owner.onSettled() })
  await attachNewerFrame(owner)
  // Hidden behind Settings or the other world: ChatView aborts the transport.
  hook.rerender('a', false)
  hook.result.current.disconnect()
  assert.equal(storedAnswer(), 'Newer live answer', 'hiding persists the frame it owned')
  window.dispatchEvent(new Event('pagehide'))
  window.dispatchEvent(new Event(BEFORE_SHELL_RELOAD_EVENT))
  assert.equal(storedAnswer(), 'Newer live answer', 'reload while hidden restores it')
  assert.equal(text(hook.result.current.streamItems), 'Newer live answer')
  hook.unmount()
  hook = null
  assert.equal(storedAnswer(), 'Newer live answer', 'unmount while hidden keeps it')
})

test('Stop confirmed after hide retires only its cached turn before remount', async () => {
  await setup()
  const stoppedTurnOwner = hook.result.current.streamTurnOwnerRef.current
  hook.rerender('a', false)
  hook.result.current.disconnect()
  assert.equal(storedAnswer(), 'The answer before interruption', 'hide preserves the partial while Stop awaits confirmation')

  hook.result.current.clearStreamItems()
  assert.equal(storedAnswer(), 'The answer before interruption', 'hidden local retirement alone does not evict storage')
  hook.result.current.retireStoppedStreamSnapshot(stoppedTurnOwner)
  assert.equal(storedAnswer(), '', 'confirmed Stop evicts its stored partial')
  hook.unmount()
  hook = renderHook(chat => useStreamConnection(chat, { transportActive: false }), 'a')
  assert.deepEqual(hook.result.current.streamItems, [], 'remount cannot seed the stopped partial')
})

test('late hidden Stop preserves a newer same-chat twin snapshot', async () => {
  await setup()
  const stoppedTurnOwner = hook.result.current.streamTurnOwnerRef.current
  hook.rerender('a', false)
  hook.result.current.disconnect()
  writeStoredStreamSnapshot('a', {
    items: [{ type: 'text', content: 'New turn from painted twin' }],
    assistantMessageId: 'assistant-next',
  })
  hook.result.current.clearStreamItems()
  hook.result.current.retireStoppedStreamSnapshot(stoppedTurnOwner)
  assert.equal(storedAnswer(), 'New turn from painted twin')
  hook.unmount()
  hook = renderHook(chat => useStreamConnection(chat, { transportActive: false }), 'a')
  assert.equal(visibleAnswer(), 'New turn from painted twin')
})

test('Stop before first assistant identity retires the same turn after catch-up identifies it', async () => {
  const settled = deferred()
  await setup({ onCatchUpSettled: () => settled.resolve() }, [{ type: 'text', content: 'Early partial' }], null)
  const owner = hook.result.current.streamTurnOwnerRef.current
  let wire
  globalThis.fetch = async (_url, options) => new Response(new ReadableStream({ start(controller) {
    wire = controller
    options.signal.addEventListener('abort', () => controller.close(), { once: true })
  } }))
  void hook.result.current.connectToStream(true)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(hook.result.current.latestAssistantMessageIdRef.current, null)
  wire.enqueue(new TextEncoder().encode('data: {"type":"stream_snapshot","assistant_message_id":"assistant-late","items":[{"type":"text","content":"Early partial"}]}\n\ndata: {"type":"catch_up_done"}\n\n'))
  await settled.promise
  assert.equal(hook.result.current.streamTurnOwnerRef.current, owner, 'first identity belongs to clicked turn')
  hook.rerender('a', false)
  hook.result.current.disconnect()
  assert.equal(readStoredStreamSnapshot('a').assistantMessageId, 'assistant-late')
  hook.result.current.clearStreamItems()
  hook.result.current.retireStoppedStreamSnapshot(owner)
  assert.equal(storedAnswer(), '')
})

test('late Stop cannot evict an id-less replacement with identical content', async () => {
  await setup({}, [{ type: 'text', content: 'Same text' }], null)
  const stoppedTurnOwner = hook.result.current.streamTurnOwnerRef.current
  hook.result.current.clearStreamItems()
  hook.result.current.attachStartedTurn()
  hook.result.current.disconnect()
  hook.rerender('a', false)
  // A later turn paints the same prefix before it receives an assistant id.
  const replacement = hook.result.current.streamTurnOwnerRef.current
  assert.notEqual(replacement, stoppedTurnOwner)
  sessionStorage.setItem(streamSnapshotKey('a'), JSON.stringify({
    items: [{ type: 'text', content: 'Same text' }],
    assistantMessageId: null,
    turnOwner: replacement,
  }))
  assert.equal(storedAnswer(), 'Same text')
  hook.result.current.retireStoppedStreamSnapshot(stoppedTurnOwner)
  assert.equal(storedAnswer(), 'Same text')
})

test('repeated attachment shares a live stream but explicit Retry replaces it', async () => {
  await setup()
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push(options.signal)
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"catch_up_done"}\n\n'))
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await Promise.resolve()
  void hook.result.current.connectToStream(true)
  assert.equal(requests.length, 1)
  hook.result.current.retry()
  assert.equal(requests.length, 2)
  assert.equal(requests[0].aborted, true)
})

test('a shared pending GET still has a no-read deadline, cancelled by unmount', async () => {
  await setup()
  window.__MOBIUS_KEPT_SOCKET_DEADMAN_MS = 10
  const replacement = deferred()
  const requests = []
  globalThis.fetch = (url, options) => {
    requests.push(options.signal)
    if (requests.length === 2) replacement.resolve()
    return new Promise((resolve, reject) => {
      options.signal.addEventListener('abort', () => reject(
        Object.assign(new Error('aborted'), { name: 'AbortError' }),
      ), { once: true })
    })
  }
  void hook.result.current.connectToStream(true)
  void hook.result.current.connectToStream(true)
  assert.equal(requests.length, 1)
  await replacement.promise
  assert.equal(requests.length, 2)
  assert.equal(requests[0].aborted, true)
  hook.unmount()
  hook = null
  assert.equal(requests[1].aborted, true)
})


test('a successful attachment announcing network recovery must not cancel itself', async () => {
  await setup()
  const requests = []
  const checked = verifyConnectivity()
  globalThis.fetch = async (url, options) => {
    requests.push(options.signal)
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"catch_up_done"}\n\n'))
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await checked
  await Promise.resolve()
  assert.equal(requests.length, 1)
  assert.equal(requests[0].aborted, false)
})

test('a redundant online signal after catchup settled neither replaces the stream nor raises an error', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const settled = deferred()
  await setup({ onCatchUpSettled: () => settled.resolve() })
  let requests = 0
  globalThis.fetch = async (url, options) => {
    requests++
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"catch_up_done"}\n\n'))
      options.signal.addEventListener('abort', () => controller.close(), { once: true })
    } }), { status: 200 })
  }
  void hook.result.current.connectToStream(true)
  await settled.promise
  window.dispatchEvent(new Event('online'))
  t.mock.timers.tick(1600)
  assert.equal(requests, 1)
  assert.equal(hook.result.current.connectionError, null)
})
