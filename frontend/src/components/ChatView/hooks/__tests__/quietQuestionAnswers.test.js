// Saved close answers must acknowledge durable intent without manufacturing stream activity.
import { test, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { IDBFactory } from 'fake-indexeddb'
import { renderHook } from './react-hook-shim.mjs'
import { verifyConnectivity } from '../../../../lib/connectivityStore.js'
import useStreamConnection from '../../useStreamConnection.js'
import { restartCardSelectedOptions } from '../../restartCard.js'
import { shouldRepairRuntimeStream } from '../../chatRuntimeState.js'
import { clearOutboxForTests, listIntents, outboxPrincipalKey, retireIntent, subscribeOutboxChanges } from '../../chatOutbox.js'
import { writeStoredStreamSnapshot } from '../../streamSnapshotCache.js'
import { pressRestartOnce } from '../../requestEntries.js'
import { readFileSync } from 'node:fs'

const original = Object.fromEntries(
  ['window', 'document', 'sessionStorage', 'fetch', 'localStorage', 'indexedDB'].map(key => [key, globalThis[key]]),
)
let hook
let token

afterEach(() => {
  hook?.unmount()
  hook = null
  for (const [key, value] of Object.entries(original)) {
    if (value === undefined) delete globalThis[key]
    else globalThis[key] = value
  }
})

async function setup(callbacks = {}) {
  globalThis.window = Object.assign(new EventTarget(), { innerHeight: 800 })
  globalThis.document = Object.assign(new EventTarget(), { visibilityState: 'visible' })
  const values = new Map()
  globalThis.sessionStorage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  }
  token = `stub.${Buffer.from(JSON.stringify({ sub: 'owner', epoch: 3 })).toString('base64url')}.stub`
  globalThis.localStorage = { getItem: key => key === 'token' ? token : null }
  globalThis.indexedDB = new IDBFactory()
  await clearOutboxForTests()
  writeStoredStreamSnapshot('a', {
    items: [{ type: 'text', content: 'Existing answer' }], assistantMessageId: 'assistant-a',
  })
  globalThis.fetch = async () => Response.json({ ready: true, boot_id: 'quiet-fixture' })
  await verifyConnectivity()
  hook = renderHook(chat => useStreamConnection(chat, callbacks), 'a')
}

const answerOptions = {
  hidden: true, cid: 'answer-cid', question_id: 'saved-card',
  answers: { 'Anything else?': 'No' }, selected_options: { help: ['0'] },
}

test('a started owner turn refreshes model order, not an uncut steer or duplicate', async () => {
  let refreshes = 0
  await setup({ onOwnerSendAccepted: () => { refreshes++ } })
  globalThis.fetch = async () => Response.json({ status: 'steered' }, { status: 202 })
  await hook.result.current.sendMessage('new message')
  await hook.result.current.sendMessage('fast-forward', undefined, { forceSteer: true, consumePendingCids: ['queued-cid'] })
  assert.equal(refreshes, 0, 'provider delivery and the cut are still pending')
  globalThis.fetch = async () => Response.json({ status: 'started' }, { status: 202 })
  await hook.result.current.sendMessage('first turn')
  assert.equal(refreshes, 1)
  await hook.result.current.sendMessage('control', undefined, { hidden: true })
  assert.equal(refreshes, 1)
  globalThis.fetch = async () => Response.json({ status: 'duplicate' }, { status: 200 })
  await hook.result.current.sendMessage('retry')
  assert.equal(refreshes, 1)
  globalThis.fetch = async () => Response.json({ status: 'queued' }, { status: 202 })
  await hook.result.current.sendMessage('just queued')
  assert.equal(refreshes, 1)
  globalThis.fetch = async () => Response.json({ status: 'queued', started: true }, { status: 202 })
  await hook.result.current.sendMessage('wake older queue')
  assert.equal(refreshes, 2)
})

for (const running of [false, true]) {
  test(`quiet answer with running=${running} keeps current content without a stream request`, async () => {
    await setup()
    const requests = []
    globalThis.fetch = async (url, options) => {
      requests.push({ url, ...options })
      return Response.json({ status: 'answered', answer_turn: 'none', running })
    }
    const response = await hook.result.current.sendMessage('- Anything else?: No', undefined, answerOptions)
    assert.equal(response.answer_turn, 'none')
    assert.equal(requests.length, 1)
    assert.equal(requests[0].method, 'POST')
    assert.deepEqual(JSON.parse(requests[0].body).selected_options, { help: ['0'] })
    assert.deepEqual(hook.result.current.streamItems, [{ type: 'text', content: 'Existing answer' }])
    assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-a')
    assert.equal(hook.result.current.isStreaming, false, 'answer does not advertise a new stream')
    assert.deepEqual(await listIntents(outboxPrincipalKey(token)), [])
  })
}

test('quiet duplicate acknowledgement also does not reconnect a still-finishing publisher', async () => {
  await setup()
  let requests = 0
  globalThis.fetch = async () => {
    requests++
    return Response.json({ status: 'duplicate', answer_turn: 'none', running: true })
  }
  await hook.result.current.sendMessage('No', undefined, answerOptions)
  assert.equal(requests, 1)
  assert.equal(hook.result.current.isStreaming, false)
})

test('quiet rejection exposes server explanation and retires replay without disturbing the transcript', async () => {
  await setup()
  globalThis.fetch = async () => Response.json({ detail: 'This Goal still needs a durable next owner.' }, { status: 409 })
  await assert.rejects(hook.result.current.sendMessage('No', undefined, answerOptions), error => {
    assert.equal(error.detail, 'This Goal still needs a durable next owner.')
    assert.equal(error.status, 409)
    return true
  })
  assert.deepEqual(await listIntents(outboxPrincipalKey(token)), [])
  assert.equal(hook.result.current.streamItems[0].content, 'Existing answer')
  assert.equal(hook.result.current.isStreaming, false)
})

test('ambiguous quiet answer preserves exact option identities in the durable retry payload', async () => {
  await setup()
  globalThis.fetch = async () => Response.json({ detail: 'Temporarily unavailable' }, { status: 503 })
  await assert.rejects(hook.result.current.sendMessage('No', undefined, answerOptions), error => error.outboxRetained === true)
  const intents = await listIntents(outboxPrincipalKey(token))
  assert.equal(intents.length, 1)
  assert.equal(intents[0].type, 'answer')
  assert.equal(intents[0].body.cid, 'answer-cid')
  assert.deepEqual(intents[0].body.selected_options, { help: ['0'] })
  assert.deepEqual(intents[0].body.answers, { 'Anything else?': 'No' })
  assert.equal(hook.result.current.isStreaming, false)
})

test('quiet answer does not abort the original publishers active connection', async () => {
  await setup()
  let resolveStream
  const streamResponse = new Promise(resolve => { resolveStream = resolve })
  let streamSignal
  const requests = []
  globalThis.fetch = async (_url, options) => {
    requests.push(options.method || 'GET')
    if (options.method === 'POST') return Response.json({ status: 'answered', answer_turn: 'none', running: true })
    streamSignal = options.signal
    return streamResponse
  }
  hook.result.current.retry()
  await hook.result.current.sendMessage('No', undefined, answerOptions)
  assert.deepEqual(requests, ['GET', 'POST'])
  assert.equal(streamSignal.aborted, false)
  assert.equal(hook.result.current.isStreaming, true)
  assert.equal(hook.result.current.streamItems[0].content, 'Existing answer')
  hook.result.current.disconnect()
  resolveStream(new Response(null, { status: 204 }))
})

test('ordinary saved answers still attach to their resumed turn', async () => {
  await setup()
  const requests = []
  let resolveStream
  const streamResponse = new Promise(resolve => { resolveStream = resolve })
  globalThis.fetch = async (_url, options) => {
    requests.push(options.method || 'GET')
    if (options.method === 'POST') return Response.json({ status: 'answer_delivered', answer_turn: 'same' })
    return streamResponse
  }
  await hook.result.current.sendMessage('Yes', undefined, {
    ...answerOptions, answers: { 'Anything else?': 'Yes' }, selected_options: { help: ['1'] },
  })
  assert.deepEqual(requests, ['POST', 'GET'])
  hook.result.current.disconnect()
  resolveStream(new Response(null, { status: 204 }))
})

for (const source of ['acknowledgement', 'live-event', 'catchup-event']) {
  test(`${source} quiet settlement cannot release reading follow through unrelated publisher activity`, async () => {
    const responses = []
    await setup({ onQuestionResponseStart: key => responses.push(key) })
    let wire
    const body = new ReadableStream({ start(controller) { wire = controller } })
    globalThis.fetch = async () => new Response(body)
    const attached = hook.result.current.connectToStream(true)
    const send = event => wire.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n`))
    const settle = () => new Promise(resolve => setImmediate(resolve))
    send({ type: 'stream_snapshot', items: [
      { type: 'text', content: 'Existing answer' },
      { type: 'question', question_id: 'saved-card', questions: [{ question: 'Anything else?' }] },
    ], assistant_message_id: 'assistant-a' })
    const event = { type: 'answers_applied', question_id: 'saved-card', answers: { 'Anything else?': 'No' }, answer_turn: 'none' }
    if (source === 'catchup-event') send(event)
    send({ type: 'catch_up_done' })
    await settle()
    if (source === 'acknowledgement') {
      // A same-card response baseline might already have been armed before a
      // definitive quiet ack; only that exact baseline must be cancelled.
      hook.result.current.patchQuestionAnswers('saved-card', event.answers)
      hook.result.current.patchQuestionAnswers('saved-card', event.answers, event)
    } else if (source === 'live-event') {
      send(event)
      await settle()
    }
    send({ type: 'text_final', content: 'Publisher finished' })
    await settle()
    assert.deepEqual(responses, [])
    assert.deepEqual(hook.result.current.streamItems.find(item => item.type === 'question').answers, event.answers)
    // The quiet option must not disable another question's ordinary handoff.
    hook.result.current.patchQuestionAnswers('other-card', { 'A new question': 'Yes' })
    send({ type: 'text_final', content: 'Ordinary response' })
    await settle()
    assert.deepEqual(responses, ['question_id:other-card'])
    hook.result.current.disconnect()
    wire.close()
    await attached
  })
}


test('authoritative queued follow-up runtime attaches through the existing owner after a quiet ack', async () => {
  await setup()
  const requests = []
  let wire
  const body = new ReadableStream({ start(controller) { wire = controller } })
  globalThis.fetch = async (_url, options) => {
    requests.push(options.method || 'GET')
    if (options.method === 'POST') return Response.json({ status: 'answered', answer_turn: 'none', running: true })
    return new Response(body)
  }
  await hook.result.current.sendMessage('No', undefined, answerOptions)
  assert.deepEqual(requests, ['POST'], 'quiet acknowledgement alone never invents activity')
  // ChatView's existing active-turn poll/system-event reconciliation supplies
  // this actual runtime. Its attachment policy, not the quiet send, owns B.
  const runtime = { running: true, pendingQuestionId: null, activeAssistantMessageId: 'assistant-b' }
  assert.equal(shouldRepairRuntimeStream({
    ...runtime, isStreaming: hook.result.current.isStreaming,
    connectionError: hook.result.current.connectionError,
  }), true)
  const attached = hook.result.current.connectToStream(true)
  // Concurrent system reconciliation and polling must still share one GET.
  await hook.result.current.connectToStream(true)
  assert.deepEqual(requests, ['POST', 'GET'])
  for (const event of [
    { type: 'stream_snapshot', items: [{ type: 'text', content: 'Queued B answer' }], assistant_message_id: 'assistant-b' },
    { type: 'catch_up_done' },
  ]) wire.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n`))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(hook.result.current.streamItems[0].content, 'Queued B answer')
  assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-b')
  hook.result.current.disconnect()
  wire.close()
  await attached
})

for (const answer of [false, true]) {
  test(`${answer ? 'answer' : 'message'} waits in durable local ownership without a POST or stream reset when service is not ready`, async () => {
    await setup()
    globalThis.fetch = async () => Response.json({ ready: false, boot_id: 'quiet-fixture' }, { status: 503 })
    await verifyConnectivity()
    const requests = []
    globalThis.fetch = async (url, options) => { requests.push({ url, ...options }); throw new Error('No delivery allowed') }
    const options = answer ? answerOptions : { cid: 'local-message' }
    const result = await hook.result.current.sendMessage('Saved locally', undefined, options)
    assert.equal(result.status, 'locally_queued')
    assert.equal(requests.length, 0)
    assert.equal(hook.result.current.isStreaming, false)
    assert.deepEqual(hook.result.current.streamItems, [{ type: 'text', content: 'Existing answer' }])
    assert.equal(hook.result.current.streamAssistantMessageId, 'assistant-a')
    const records = await listIntents(outboxPrincipalKey(token))
    assert.equal(records.length, 1)
    assert.equal(records[0].locallyQueued, true)
    assert.equal(records[0].body.cid, options.cid)
    if (answer) assert.deepEqual(records[0].body.selected_options, { help: ['0'] })
  })
}

test('a follow-up explicitly handed to the outbox cannot race an interactive POST even when service is ready', async () => {
  await setup()
  let posts = 0
  globalThis.fetch = async () => { posts++; throw new Error('Outbox owns this delivery') }
  const result = await hook.result.current.sendMessage('B', undefined, {
    cid: 'after-answer', queueOnly: true, deferDelivery: true,
  })
  assert.equal(result.status, 'locally_queued')
  assert.equal(posts, 0)
  assert.equal(hook.result.current.isStreaming, false)
  const records = await listIntents(outboxPrincipalKey(token))
  assert.equal(records.length, 1)
  assert.equal(records[0].body.content, 'B')
  assert.equal(records[0].locallyQueued, true)
})


test('a receipt that wins the dispatch claim cannot start a phantom answer turn', async () => {
  await setup()
  let posts = 0
  globalThis.fetch = async () => { posts++; return Response.json({ status: 'started' }) }
  const unsubscribe = subscribeOutboxChanges(change => {
    if (change.kind === 'enqueue' && change.record.cid === answerOptions.cid) {
      void retireIntent(answerOptions.cid, { chatId: 'a', outcome: 'delivered' })
    }
  })
  try {
    const response = await hook.result.current.sendMessage('No', undefined, answerOptions)
    assert.equal(response.status, 'locally_settled')
    assert.equal(posts, 0)
    assert.equal(hook.result.current.isStreaming, false)
    assert.equal(hook.result.current.streamItems[0].content, 'Existing answer')
  } finally { unsubscribe() }
})


for (const approvesRestart of [false, true]) {
  test(`offline Restart v2 ${approvesRestart ? 'approval' : 'written feedback'} keeps its exact authority and continuation outcome`, async () => {
    await setup()
    const action = { type: 'restart', version: 2, restart_option_id: 'restart-exact' }
    const questions = [{ id: 'restart-question', question: 'Restart?', options: [{ id: 'restart-exact', label: 'Restart now' }] }]
    // Written text equal to the action label still must not acquire its ID.
    const rawSelection = { 'Restart?': approvesRestart ? 'Restart now' : '__other__' }
    const selected = restartCardSelectedOptions(action, questions, rawSelection)
    assert.deepEqual(selected, approvesRestart ? { 'restart-question': ['restart-exact'] } : {})
    const options = { hidden: true, cid: 'restart-answer', question_id: 'restart-card',
      answers: { 'Restart?': 'Restart now' }, selected_options: selected }
    globalThis.fetch = async () => Response.json({ ready: false, boot_id: 'quiet-fixture' }, { status: 503 })
    await verifyConnectivity()
    const local = await hook.result.current.sendMessage('Restart now', undefined, options)
    assert.equal(local.status, 'locally_queued')
    const [record] = await listIntents(outboxPrincipalKey(token))
    assert.deepEqual(record.body.selected_options, approvesRestart ? { 'restart-question': ['restart-exact'] } : undefined,
      'the transport omits empty selections; written feedback carries no action authority')
    assert.equal(hook.result.current.streamItems[0].content, 'Existing answer')

    globalThis.fetch = async () => Response.json({ ready: true, boot_id: 'quiet-fixture' })
    await verifyConnectivity()
    let resolveStream
    const streamResponse = new Promise(resolve => { resolveStream = resolve })
    const requests = []
    globalThis.fetch = async (_url, request) => {
      requests.push(request)
      return request.method === 'POST'
        ? Response.json({ status: approvesRestart ? 'restart_requested' : 'started', answer_turn: approvesRestart ? 'none' : 'new' })
        : streamResponse
    }
    const response = await hook.result.current.sendMessage('Restart now', undefined, options)
    assert.equal(response.answer_turn, approvesRestart ? 'none' : 'new')
    assert.deepEqual(JSON.parse(requests[0].body).selected_options, record.body.selected_options)
    assert.deepEqual(requests.map(request => request.method || 'GET'), approvesRestart ? ['POST'] : ['POST', 'GET'])
    hook.result.current.disconnect()
    resolveStream(new Response(null, { status: 204 }))
  })
}

test('Restart now on a card entry posts only its selection and leaves the stream as it is', async () => {
  await setup()
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push({ url, ...options })
    return Response.json({
      status: 'restart_requested', answer_turn: 'none', running: false,
      question_id: 'list-card', request_id: 'req-restart', state: { status: 'restart_requested' },
    }, { status: 202 })
  }
  const response = await hook.result.current.sendMessage('Restart now', undefined, {
    hidden: true, question_id: 'list-card',
    selected_options: { 'req-restart': ['opt-restart'] }, entryPress: true,
  })
  assert.equal(response.status, 'restart_requested')
  assert.equal(requests.length, 1)
  assert.match(requests[0].url, /\/api\/chats\/a\/messages$/)
  const body = JSON.parse(requests[0].body)
  // The documented press: content, hidden, question_id and the one selection.
  // Timezone and viewport ride every send; no answers, files or replay cid.
  assert.deepEqual(Object.keys(body).sort(), ['content', 'hidden', 'question_id', 'selected_options', 'timezone', 'viewport'])
  assert.deepEqual(body.selected_options, { 'req-restart': ['opt-restart'] })
  assert.equal(body.hidden, true)
  assert.equal(body.question_id, 'list-card')
  assert.deepEqual(hook.result.current.streamItems, [{ type: 'text', content: 'Existing answer' }])
  assert.equal(hook.result.current.isStreaming, false)
  assert.deepEqual(await listIntents(outboxPrincipalKey(token)), [], 'a restart press is never queued for later')
})

// The press every Restart now button sends (requestListMixedCard.test.js
// checks each button path produces exactly this), sent the way ChatView
// sends it. The backend route test posts the same fixture.
const RESTART_PRESS = {
  questionId: 'card-1', requestId: 'req-restart', selectedOptions: { 'req-restart': ['opt-restart'] },
}

test('the Restart now body the interface sends is the fixture the backend route accepts', async () => {
  await setup()
  Object.assign(globalThis.window, { innerWidth: 390, innerHeight: 844, devicePixelRatio: 3 })
  const realIntl = globalThis.Intl
  globalThis.Intl = { ...realIntl, DateTimeFormat: () => ({ resolvedOptions: () => ({ timeZone: 'Etc/UTC' }) }) }
  const bodies = []
  globalThis.fetch = async (_url, options) => {
    bodies.push(JSON.parse(options.body))
    return Response.json({ status: 'restart_requested', answer_turn: 'none', state: { status: 'restart_requested' } }, { status: 202 })
  }
  try {
    await pressRestartOnce({ ...RESTART_PRESS, send: hook.result.current.sendMessage, readDetail: async () => null })
  } finally { globalThis.Intl = realIntl }
  const fixture = readFileSync(new URL('../../../../../../backend/tests/fixtures/restart_entry_press_body.json', import.meta.url), 'utf8')
  const expected = JSON.parse(fixture
    .replaceAll('<QUESTION_ID>', RESTART_PRESS.questionId)
    .replaceAll('<REQUEST_ID>', RESTART_PRESS.requestId)
    .replaceAll('<RESTART_OPTION_ID>', RESTART_PRESS.selectedOptions[RESTART_PRESS.requestId][0]))
  assert.deepEqual(bodies, [expected])
})

test('a refused Restart now press keeps the stream and leaves nothing to replay', async () => {
  await setup()
  globalThis.fetch = async () => Response.json({
    detail: { code: 'question_state_changed', message: 'This restart is no longer offered on this card.' },
  }, { status: 410 })
  await assert.rejects(hook.result.current.sendMessage('Restart now', undefined, {
    hidden: true, question_id: 'list-card', selected_options: { r: ['o'] }, entryPress: true,
  }), error => error.status === 410 && error.detail === 'This restart is no longer offered on this card.')
  assert.equal(hook.result.current.streamItems[0].content, 'Existing answer')
  assert.deepEqual(await listIntents(outboxPrincipalKey(token)), [])
})

const pressOptions = {
  hidden: true, question_id: 'list-card', selected_options: { 'req-restart': ['opt-restart'] }, entryPress: true,
}

test('a Restart now press whose response is lost or refused is never sent again', async () => {
  await setup()
  let posts = 0
  globalThis.fetch = async (_url, options) => {
    if (options?.method === 'POST') {
      posts++
      // The server commits the press, then the connection drops.
      throw new TypeError('Failed to fetch')
    }
    return Response.json({ ready: true, boot_id: 'quiet-fixture' })
  }
  await assert.rejects(hook.result.current.sendMessage('Restart now', undefined, pressOptions))
  assert.equal(posts, 1, 'no ambiguity retry, no replay')
  globalThis.fetch = async () => { posts++; return Response.json({ detail: 'gateway' }, { status: 502 }) }
  await assert.rejects(hook.result.current.sendMessage('Restart now', undefined, pressOptions), error => error.status === 502)
  assert.equal(posts, 2)
  assert.deepEqual(await listIntents(outboxPrincipalKey(token)), [])
  assert.equal(hook.result.current.streamItems[0].content, 'Existing answer')
})
