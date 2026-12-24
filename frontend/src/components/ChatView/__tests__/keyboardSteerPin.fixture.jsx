// The real App over an in-page fake backend with one idle chat long enough to
// scroll, for where a message sent during a live reply lands
// (keyboardSteerPin.test.js) and how a slow steer shows (steerSending.test.js).
// A send starts a turn whose reply stays live;
// `window.turn.say(text)` adds to it. A send during the turn is queued. A steer
// is accepted first; its cut then seals the reply so far, adds the steered rows
// after it and goes on in a new reply row; `window.turn.holdCut` keeps the cut
// back until `window.turn.cutNow()`, and `window.turn.holdQueue` keeps a queued
// send's answer back until `window.turn.queueNow()`. All content is invented.
import { json, encode, eventStream, respond, shellRead, systemStream } from './ownerFakeServer.js'

const CHAT = 'pin'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chat = {
  id: CHAT, title: 'Garden plan', created_at: iso(3660000), updated_at: iso(60000),
  has_messages: true, provider: 'claude', model: null, agent_settings_json: { model: 'test-model' },
}
const para = 'The beds along the south fence get the most sun, so the tomatoes and peppers go there, with basil between them and the herbs in pots by the steps. '
const messages = []
for (let i = 0; i < 8; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Plan bed ${i + 1}, please.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
}

// The id of the live reply's row; null while the chat is idle.
let replyId = null
let reply = ''
let pending = []
let queueRevision = 1
let heldCut = null
let heldQueue = null
const runtime = () => ({
  ...chat, running: !!replyId, run_id: replyId ? 'run' : null, run_status: replyId ? 'running' : null, runtime_revision: replyId ? 5 : 4,
  active_assistant_message_id: replyId, goal: null, handoff: null, pending_messages: pending, pending_revision: queueRevision, pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: [], owner_block_run_id: null, owner_requests_version: 0,
})

const nativeFetch = window.fetch.bind(window)
const system = systemStream()
let live = null
const send = event => live?.enqueue(encode({ assistant_message_id: replyId, ...event }))
const text = content => send({ type: 'text', content, text_item_id: 't1' })
const runningStream = () => eventStream(controller => {
  live = controller
  send({ type: 'stream_snapshot', items: [{ type: 'text', content: reply, text_item_id: 't1' }] })
  send({ type: 'catch_up_done', ts: Date.now() })
})

window.turn = {
  get running() { return !!replyId },
  get queued() { return pending.map(row => row.content) },
  holdCut: false,
  holdQueue: false,
  get steered() { return !!heldCut },
  cutNow() { heldCut() },
  queueNow() { heldQueue() },
  event(event) { send(event) },
  say(content) { reply += content; text(content) },
}

function queue(body) {
  const row = { role: 'user', cid: body.cid, ts: Date.now(), content: body.content, queued: true }
  pending = [...pending, row]
  queueRevision += 1
  return row
}

// The rows stay queued in the reply to the request; the cut follows it.
function steer(rows) {
  if (window.turn.holdCut) heldCut = () => cut(rows)
  else setTimeout(() => cut(rows), 60)
  return json({ status: 'steered', cut_deferred: true, pending_messages: pending, pending_revision: queueRevision }, 202)
}

function cut(rows) {
  const sealed = [{ type: 'text', content: reply }]
  const steered = rows.map(row => ({ role: 'user', id: `steered-${row.cid}`, cid: row.cid, ts: Date.now(), content: row.content, steered: true }))
  messages.push({ role: 'assistant', id: replyId, ts: Date.now(), blocks: sealed }, ...steered)
  pending = pending.filter(row => !rows.includes(row))
  queueRevision += 1
  const next = `run:after-${rows[0].cid}`
  send({ type: 'steered_into_turn', pending_revision: queueRevision, messages: steered, sealed_items: sealed, next_assistant_message_id: next, items: [] })
  replyId = next
  reply = 'On it: '
  text(reply)
}

function post(body) {
  if (body.force_steer) return steer(pending.filter(row => body.consume_pending_cids.includes(row.cid)))
  if (body.direct_steer) return steer([queue(body)])
  if (replyId) {
    const row = queue(body)
    const answer = json({ status: 'queued', position: pending.length, ts: row.ts, pending_message: row, pending_revision: queueRevision }, 202)
    return window.turn.holdQueue ? new Promise(resolve => { heldQueue = () => resolve(answer) }) : answer
  }
  replyId = 'run'
  reply = 'The new bed goes by the gate. '
  messages.push({ role: 'user', id: 'sent', cid: body.cid, ts: Date.now(), content: body.content })
  return json({ status: 'started' }, 202)
}

async function serve(path, options) {
  if (path === `/api/chats/${CHAT}/messages` && options.method === 'POST') return post(JSON.parse(options.body))
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json([{ ...chat, running: !!replyId }])
  if (path === `/api/chats/${CHAT}`) return json({ ...runtime(), messages, offset: 0, total: messages.length })
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/stream`) return replyId ? runningStream() : new Response(null, { status: 204 })
  return shellRead(path) || json({})
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  return respond(() => serve(parsed.pathname, options))
}

localStorage.setItem('token', 'fixture-token')

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
