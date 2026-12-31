// The real App over an in-page fake backend, opened on a long chat whose
// latest turn is still writing its reply. The page drives the turn through
// `window.turn`: more text, the chat's open requests changing on the stream,
// and the turn's end, in the server's recorded order (ownerFakeServer.js).
// `?carried=1` opens the chat with one request already
// open from an earlier reply. `window.blockFrames` records, every frame, where
// each block of open requests (live, answered record) is drawn.
// All content is invented.
import { json, encode, eventStream, respond, shellRead, systemStream, replayTurnEnd, replayAnswerCommit } from './ownerFakeServer.js'

const params = new URLSearchParams(location.search)
const carried = params.get('carried') === '1'
const CHAT = 'long'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chats = [{
  id: CHAT, title: 'Release notes', created_at: iso(3600000), updated_at: iso(60000),
  running: true, has_messages: true, provider: 'claude', model: null,
}]
const para = 'The changelog lists every merged change since the winter release, grouped by area, and the style guide asks for short sentences, plain words and product names in full. '
const messages = []
for (let i = 0; i < 12; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Draft part ${i + 1} of the release notes, please.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para + para }] })
}
const tone = { asking_run_id: 'a11', id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal should the release notes read?', options: [
  { id: '0', label: 'Plain and friendly', description: 'Short sentences, no jargon.' },
  { id: '1', label: 'Formal', description: 'Full sentences, product names in full.' }] }
if (carried) messages.find(message => message.id === 'a11').blocks.push({
  type: 'activity', activity_id: '23:1:3', message_index: 23, start: 1, end: 3,
  entries: [{ idx: 1, item: { type: 'thinking' } },
    { idx: 2, item: { type: 'tool', tool: 'mcp__mobius_control__owner_input', status: 'done', tool_use_id: 'ask-tone' } }],
  tool_count: 1,
})
const publish = { asking_run_id: 'a-run', id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
  prompt: 'Publish the release notes to the public site?', context: 'Publishing emails the subscriber list.', options: [
    { id: '0', label: 'Publish', description: 'Post them now and email subscribers.' },
    { id: '1', label: 'Not now', description: 'Keep them as a draft.' }] }
let open = carried ? [tone] : []
let pendingOpen = null
// The server's block site: the latest finished reply.
let blockRunId = 'a11'
let requestsVersion = carried ? 1 : 0
const projection = () => ({ requests: open, hidden: false, block_run_id: blockRunId, requests_version: requestsVersion })
// `?idle=1`: the chat opens at rest, and the owner's answer on the block
// (`?carried=1`) starts the turn; otherwise it opens with the turn that the
// owner's message started already running.
const idle = params.get('idle') === '1'
chats[0].agent_settings_json = { model: 'test-model' }
if (!idle) messages.push({ role: 'user', id: 'u-run', cid: 'c-run', ts: now - 120000, content: 'Now write the summary section.' })
let running = !idle
// The server's runtime_revision: the id of the chat's latest run lifecycle
// row, written at every start and close, so it only rises. The client keeps
// the newest revision it has read and drops an older one.
let runUpdates = 5
chats[0].running = running
let reply = 'Here is the summary section. ' + para

// `?saved=1`: a read while the turn runs returns its reply as written so far, as
// the server saves it.
const read = () => (running && params.get('saved') === '1'
  ? [...messages, { role: 'assistant', id: 'a-run', ts: now - 110000, blocks: [{ type: 'text', content: reply }] }]
  : messages)
const detail = () => ({
  ...chats[0], running, messages: read(), offset: 0, total: read().length,
  run_id: running ? 'a-run' : null, run_status: running ? 'running' : null, runtime_revision: runUpdates,
  active_assistant_message_id: running ? 'a-run' : null, goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: open, owner_block_run_id: blockRunId, owner_requests_version: requestsVersion,
})
const runtime = () => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail()
  return rest
}

const nativeFetch = window.fetch.bind(window)
const system = systemStream()
let live = null
const send = event => live?.enqueue(encode({ assistant_message_id: 'a-run', ...event }))
const runningStream = () => eventStream(controller => {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [{ type: 'text', content: reply, text_item_id: 't1' }], assistant_message_id: 'a-run' }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
})

// The turn, as the page drives it.
window.turn = {
  text(content) { reply += content; send({ type: 'text', content, text_item_id: 't1' }) },
  // The agent records a request: it is not shown, so nothing is published
  // until the turn ends.
  ask(which = 'publish') {
    const request = which === 'tone' ? tone : publish
    if (!(pendingOpen || open).some(entry => entry.id === request.id)) pendingOpen = [...(pendingOpen || open), request]
  },
  // The run ends, in the server's order; the stream's last text comes first.
  end() {
    const endedAt = Date.now()
    send({ type: 'text_final', content: reply, text_item_id: 't1' })
    const stream = live
    live = null
    return replayTurnEnd({
      chatId: CHAT, runId: 'a-run', endedAt, shows: !!pendingOpen,
      show() { open = pendingOpen; pendingOpen = null; requestsVersion += 1 },
      finish() {
        messages.push({ role: 'assistant', id: 'a-run', ts: now - 110000, run_ended_ts: endedAt, blocks: [{ type: 'text', content: reply }] })
        blockRunId = 'a-run'
        requestsVersion += 1
        running = false
        runUpdates += 1
        chats[0].running = false
        chats[0].updated_at = new Date().toISOString()
      },
      projection,
      chat: event => stream?.enqueue(encode({ assistant_message_id: 'a-run', ...event })),
      system: system.send,
      closeStream: () => stream?.close(),
    })
  },
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  // Every response takes a little time, as it does over a real network.
  return respond(() => serve(parsed.pathname, options))
}

async function serve(path, options) {
  if (path === `/api/chats/${CHAT}/messages` && options.method === 'POST') {
    running = true
    runUpdates += 1
    chats[0].running = true
    return json({}, 202)
  }
  if (path === `/api/chats/${CHAT}/input-requests/answers` && (options.method || '').toUpperCase() === 'POST') {
    // The owner answers on the block: the answer's hidden row, and its turn.
    const body = JSON.parse(options.body)
    const ids = new Set(body.answers.map(item => item.request_id))
    const answers = body.answers.map(item => {
      const request = open.find(entry => entry.id === item.request_id)
      const labels = (item.selected || []).map(id => request.options.find(option => option.id === id)?.label)
      return {
        key: request.key, kind: request.kind, prompt: request.prompt,
        ...(labels.length ? { selected: labels, chosen: item.selected } : {}), ...(item.text ? { text: item.text } : {}),
        asked: { id: request.id, kind: request.kind, prompt: request.prompt, context: request.context, options: request.options, asking_run_id: request.asking_run_id },
      }
    })
    const row = {
      role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '',
      ts: Date.now(), cid: body.cid, owner_answers: answers, owner_block_run_id: blockRunId,
    }
    messages.push(row)
    open = open.filter(entry => !ids.has(entry.id))
    requestsVersion += 1
    running = true
    runUpdates += 1
    chats[0].running = true
    chats[0].updated_at = new Date().toISOString()
    await replayAnswerCommit({ chatId: CHAT, runId: 'a-run', projection, system: system.send })
    return json({ status: 'started', answer_turn: 'new', message: row, requests: open, block_run_id: blockRunId, requests_version: requestsVersion }, 202)
  }
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat })))
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/stream`) return running ? runningStream() : new Response(null, { status: 204 })
  return shellRead(path) || json({})
}

localStorage.setItem('token', 'fixture-token')

// Every frame from `start()` until `stop()`: each block of open requests (the
// live block, an answered record), where it is in the list and
// whether any of it is inside the scroller's view, with the scroll position.
window.blockFrames = {
  frames: [],
  start() {
    this.frames = []
    this.running = true
    const tick = () => {
      if (!this.running) return
      const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.querySelector('.chat__list > li'))
      const list = scroller?.querySelector('.chat__list')
      const view = scroller?.getBoundingClientRect()
      const rows = list ? [...list.children] : []
      const blocks = [...document.querySelectorAll('.owner-requests-row, .owner-requests-record')].map(node => {
        const box = node.getBoundingClientRect()
        return {
          kind: node.classList.contains('owner-requests-record') ? 'record' : node.classList.contains('owner-requests-row--aside') ? 'line'
            : node.querySelector('.owner-requests[data-collapsed], .owner-requests--collapsed') ? 'folded' : 'live',
          inList: list?.contains(node) ?? false,
          index: rows.indexOf(node),
          of: rows.length,
          top: view ? Math.round(box.top - view.top) : null,
          height: Math.round(box.height),
          ids: [...node.querySelectorAll('[data-request-id]')].map(entry => entry.dataset.requestId),
          inView: !!view && box.height > 0 && box.bottom > view.top && box.top < view.bottom,
        }
      })
      this.frames.push({
        t: Math.round(performance.now()),
        scrollTop: scroller ? Math.round(scroller.scrollTop) : null,
        mode: scroller?.dataset.scrollMode ?? null,
        scrollHeight: scroller?.scrollHeight ?? null,
        clientHeight: scroller?.clientHeight ?? null,
        rows: rows.length,
        keys: rows.map(node => node.dataset.key || node.className.split(' ').at(-1)).join('|'),
        blocks,
        thinking: !!document.querySelector('.chat__msg--pending-reply'),
      })
      requestAnimationFrame(tick)
    }
    requestAnimationFrame(tick)
  },
  stop() { this.running = false; return this.frames },
}

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
