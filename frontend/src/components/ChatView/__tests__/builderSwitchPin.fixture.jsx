// The real App over an in-page fake backend with two idle chats, for a send in
// Builder followed by a switch back to Standard (builderSwitchPin.test.js), what
// a copy returning from hidden shows first (builderSwitchFrames.test.js), and a
// New chat after an outage (newChatAfterOutage.test.js). `pin` is long enough to
// scroll;
// `other` only makes Builder hold two tabs. A send is saved as the server saves
// it and starts a turn whose reply streams on until `window.turn.end()`, in the
// server's recorded order (ownerFakeServer.js); `window.turn.say(text)` adds to
// that reply and `window.turn.event(event)` sends one of the turn's events. A
// send during a turn is queued, and `window.turn.acted` lists the stops and
// steers asked for. `window.turn.ask()` has the reply ask a question and
// `window.turn.answered()` answers it as from another device, each publishing
// what the server does.
// `window.outage(true)` makes the backend unreachable; `window.creates` lists
// the ids New chat asked to create since the page loaded. A test may set, before
// the page loads, `pin`'s `window.pinGoal`, `window.pinWaits` and
// `window.pinExchanges` (its length), and at any time `window.readLatency`. With
// `window.paged` a read returns only a page of the chat, older ones after
// `window.olderLatency`; `window.pinHelper` puts a helper's hidden result that
// many rows before `pin`'s end. All content is invented.
import { json, encode, eventStream, respond, shellRead, systemStream, replayTurnEnd } from './ownerFakeServer.js'

const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chat = (id, title, offset) => ({
  id, title, created_at: iso(offset + 3600000), updated_at: iso(offset),
  running: false, has_messages: true, provider: 'claude', model: null, agent_settings_json: { model: 'test-model' },
})
const chats = [chat('pin', 'Garden plan', 60000), chat('other', 'Reading list', 120000)]
const para = 'The beds along the south fence get the most sun, so the tomatoes and peppers go there, with basil between them and the herbs in pots by the steps. '
const transcripts = { pin: [], other: [] }
for (let i = 0; i < (window.pinExchanges ?? 8); i += 1) {
  transcripts.pin.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: (now - 3000000 + i * 60000), content: `Plan bed ${i + 1}, please.` })
  transcripts.pin.push({ role: 'assistant', id: `a${i}`, ts: (now - 2990000 + i * 60000), run_ended_ts: (now - 2980000 + i * 60000), blocks: [{ type: 'text', content: para + para }] })
}
if (window.pinHelper) transcripts.pin.splice(-window.pinHelper, 0, { role: 'user', id: 'helper', cid: 'helper', hidden: true, kind: 'delegation_result', steered: true, steered_owner: false, ts: transcripts.pin.at(-window.pinHelper).ts - 5, content: 'A helper finished.' })
transcripts.other.push({ role: 'user', id: 'o-u0', cid: 'o-c0', ts: (now - 200000), content: 'Suggest three novels.' })
transcripts.other.push({ role: 'assistant', id: 'o-a0', ts: (now - 190000), run_ended_ts: (now - 180000), blocks: [{ type: 'text', content: 'Here are three.' }] })

let running = null
let turns = 0
let reply = ''
let pending = []
let queueRevision = 1
let offline = false
// The question the running reply asked, and its answers once it has them.
let asked = null
let ownerVersion = 0
window.creates = []
const replyRow = row => ({ role: 'assistant', ...row, blocks: [{ type: 'text', content: reply }, ...(asked ? [asked.block] : [])] })
const detail = id => {
  const busy = running?.chatId === id
  // A reply that asks is saved so far, with its card.
  const messages = busy && asked ? [...transcripts[id], replyRow({ id: running.runId, ts: asked.ts })] : transcripts[id]
  return {
    ...chats.find(entry => entry.id === id), running: busy, messages, offset: 0, total: messages.length,
    run_id: busy ? running.runId : null, run_status: busy ? 'running' : null, runtime_revision: 3 + turns * 2 + (busy ? 0 : 1),
    active_assistant_message_id: busy ? running.runId : null, goal: (id === 'pin' && window.pinGoal) || null, handoff: null, pending_messages: busy ? pending : [], pending_revision: queueRevision, pending_question_id: busy && asked && !asked.block.answers ? asked.block.question_id : null,
    waits: (id === 'pin' && window.pinWaits) || [], background_helpers: [], owner_requests: [], owner_block_run_id: null, owner_requests_version: ownerVersion,
  }
}
const runtime = id => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail(id)
  return rest
}

const nativeFetch = window.fetch.bind(window)
const system = systemStream()
let live = null
const runningStream = () => eventStream(controller => {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [{ type: 'text', content: reply, text_item_id: 't1' }, ...(asked ? [asked.block] : [])], assistant_message_id: running.runId }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
})

// What changing the open card publishes, after its commit.
const ownerChanged = () => {
  ownerVersion += 1
  const { chatId, runId } = running
  system.send({ type: 'chat_wait_changed', chatId, chat_id: chatId, source: 'owner_requests' })
  live.enqueue(encode({ type: 'owner_requests_changed', requests: [], hidden: !asked.block.answers, block_run_id: null, requests_version: ownerVersion, assistant_message_id: runId }))
}

window.turn = {
  get running() { return !!running },
  acted: [],
  get attached() { return !!live },
  get queued() { return pending.map(row => row.content) },
  say(text) {
    reply += text
    live.enqueue(encode({ type: 'text', content: text, text_item_id: 't1', assistant_message_id: running.runId }))
  },
  event(event) { live.enqueue(encode({ assistant_message_id: running.runId, ...event })) },
  ask() {
    asked = { ts: Date.now(), block: { type: 'question', question_id: 'q1', questions: [{ question: 'Sun or shade for the new bed?', options: [{ label: 'Sun' }, { label: 'Shade' }] }] } }
    ownerChanged()
    window.turn.event(asked.block)
  },
  answered() {
    asked.block = { ...asked.block, answers: { 'Sun or shade for the new bed?': 'Sun' } }
    ownerChanged()
    window.turn.event({ type: 'answers_applied', question_id: 'q1', answers: asked.block.answers })
  },
  // A whole exchange happens in `pin` from another device, unseen by this page.
  elsewhere() {
    const at = Date.now()
    transcripts.pin.push({ role: 'user', id: `else-${at}`, cid: `else-${at}`, ts: at, content: 'And the path?' },
      { role: 'assistant', id: `else-a-${at}`, ts: at + 1, run_ended_ts: at + 2, blocks: [{ type: 'text', content: 'Gravel.' }] })
    turns += 1
    chats.find(entry => entry.id === 'pin').updated_at = new Date().toISOString()
  },
  changed() { system.send({ type: 'chat_wait_changed', chatId: 'pin', chat_id: 'pin', source: 'timer' }) },
  end() {
    const { chatId, runId } = running
    const endedAt = Date.now()
    live?.enqueue(encode({ type: 'text_final', content: reply, text_item_id: 't1', assistant_message_id: runId }))
    const stream = live
    live = null
    return replayTurnEnd({
      chatId, runId, endedAt, shows: false, show() {},
      finish() {
        transcripts[chatId].push(replyRow({ id: runId, ts: endedAt, run_ended_ts: endedAt }))
        ownerVersion += 1
        asked = null
        chats.find(entry => entry.id === chatId).updated_at = new Date().toISOString()
        running = null
      },
      projection: () => ({ requests: [], hidden: false, block_run_id: runId, requests_version: ownerVersion }),
      chat: event => stream?.enqueue(encode({ assistant_message_id: runId, ...event })),
      system: system.send,
      closeStream: () => stream?.close(),
    })
  },
}

window.outage = down => {
  offline = down
  if (down) system.drop()
  else window.dispatchEvent(new Event('online'))
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  if (offline) throw new TypeError('Failed to fetch')
  return respond(() => serve(parsed.pathname, options, parsed.searchParams), parsed.searchParams.has('before') ? window.olderLatency ?? window.readLatency : window.readLatency)
}

// With `window.paged`, a read returns the server's window of rows
// (_chat_detail_window): the latest `limit`, those before a cursor, or those
// from one row above a saved place.
function windowed(value, params) {
  if (!window.paged || !params?.has('limit')) return value
  const limit = Number(params.get('limit'))
  const total = value.messages.length
  const key = params.get('anchor')
  const at = key ? value.messages.findIndex(row => row.id === key || row.cid === key) : -1
  const before = params.has('before') ? Math.min(Number(params.get('before')), total) : null
  const start = at >= 0 ? Math.max(0, at - 1) : Math.max(0, (before ?? total) - limit)
  const end = at >= 0 ? Math.min(total, at + limit) : before ?? total
  return { ...value, messages: value.messages.slice(start, end), offset: start, total, ...(key ? { requested_anchor_found: at >= 0 } : {}) }
}

async function serve(path, options, params) {
  const method = (options.method || 'GET').toUpperCase()
  let match = path.match(/^\/api\/chats\/([^/]+)\/messages$/)
  if (match && method === 'POST' && transcripts[match[1]]) {
    const body = JSON.parse(options.body)
    if (running) {
      if (body.force_steer) window.turn.acted.push('steer')
      const row = { role: 'user', cid: body.cid, ts: Date.now(), content: body.content, queued: true }
      pending = [...pending, row]
      queueRevision += 1
      return json({ status: 'queued', position: pending.length, ts: row.ts, pending_message: row, pending_revision: queueRevision }, 202)
    }
    turns += 1
    running = { chatId: match[1], runId: `run-${turns}` }
    reply = `Reply ${turns}: the new bed goes by the gate. `
    chats.find(entry => entry.id === match[1]).has_messages = true
    transcripts[match[1]].push({ role: 'user', id: `sent-${turns}`, cid: body.cid, ts: Date.now(), content: body.content })
    return json({ status: 'started' }, 202)
  }
  if (path === '/api/chat/stop') window.turn.acted.push('stop')
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats' && method === 'POST') {
    const asked = JSON.parse(options.body).id ?? null
    window.creates.push(asked)
    const id = asked ?? crypto.randomUUID()
    // As slow as over a phone connection, so what shows meanwhile is painted.
    await new Promise(done => setTimeout(done, 300))
    if (!transcripts[id]) {
      transcripts[id] = []
      chats.unshift({ ...chat(id, 'New chat', 0), has_messages: false })
    }
    const messages = transcripts[id]
    return json({
      ...detail(id),
      detail: { ...detail(id), session_id: messages.length ? 'session' : null, created_by_app_id: null, effective_agent_settings: { model: 'test-model' }, has_assistant_turns: messages.length > 0, auto_resume_on_limit: false },
    }, 201)
  }
  if (path === '/api/chats') return json(chats.map(entry => ({ ...entry, running: running?.chatId === entry.id })))
  match = path.match(/^\/api\/chats\/([^/]+)$/)
  if (match) return transcripts[match[1]] ? json(windowed(detail(match[1]), params)) : json({ detail: 'Not found' }, 404)
  match = path.match(/^\/api\/chats\/([^/]+)\/runtime$/)
  if (match && transcripts[match[1]]) return json(runtime(match[1]))
  match = path.match(/^\/api\/chats\/([^/]+)\/stream$/)
  if (match) return running?.chatId === match[1] ? runningStream() : new Response(null, { status: 204 })
  return shellRead(path) || json({})
}

// Shaped like the real token: a message kept on the device belongs to its owner.
localStorage.setItem('token', `x.${btoa(JSON.stringify({ sub: 'owner', scope: 'owner', exp: 4102444800 }))}.x`)

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
