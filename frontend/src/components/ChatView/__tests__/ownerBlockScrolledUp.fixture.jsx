// The real App over an in-page fake backend, opened on a long chat whose
// latest turn is still writing its reply. The page drives the turn through
// `window.turn`: more text, the chat's open requests changing on the stream,
// the turn's end (`done`), or the stream dropping so the view reconnects and
// reads the chat again. `?carried=1` opens the chat with one request already
// open from an earlier reply, which the owner's message that started the
// running turn folded aside. `window.blockFrames` records, every frame, where
// each block of open requests (live, answered record, folded line) is drawn.
// All content is invented.
const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { 'Content-Type': 'application/json' },
})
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
const tone = { id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal should the release notes read?', options: [
  { id: '0', label: 'Plain and friendly', description: 'Short sentences, no jargon.' },
  { id: '1', label: 'Formal', description: 'Full sentences, product names in full.' }] }
const publish = { id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
  prompt: 'Publish the release notes to the public site?', context: 'Publishing emails the subscriber list.', options: [
    { id: '0', label: 'Publish', description: 'Post them now and email subscribers.' },
    { id: '1', label: 'Not now', description: 'Keep them as a draft.' }] }
let open = carried ? [tone] : []
// `?idle=1`: the chat opens at rest and the owner's own message starts the
// turn; otherwise it opens with that turn already running.
const idle = params.get('idle') === '1'
if (!idle) messages.push({ role: 'user', id: 'u-run', cid: 'c-run', ts: now - 120000, content: 'Now write the summary section.' })
let running = !idle
chats[0].running = running
let reply = 'Here is the summary section. ' + para

const detail = () => ({
  ...chats[0], running, messages, offset: 0, total: messages.length,
  run_id: running ? 'run-1' : null, run_status: running ? 'running' : null, runtime_revision: running ? 5 : 6,
  active_assistant_message_id: running ? 'a-run' : null, goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: open,
})
const runtime = () => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail()
  return rest
}

const nativeFetch = window.fetch.bind(window)
const encode = event => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`)
let live = null
let system = null
const send = event => live?.enqueue(encode({ assistant_message_id: 'a-run', ...event }))
const runningStream = () => new Response(new ReadableStream({ start(controller) {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [{ type: 'text', content: reply, text_item_id: 't1' }], assistant_message_id: 'a-run' }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
} }), { headers: { 'Content-Type': 'text/event-stream' } })

// The turn, as the page drives it.
window.turn = {
  // In a chat opened at rest: the owner's message starts the turn (as from
  // another device), and the shell hears that it started.
  start() {
    messages.push({ role: 'user', id: 'u-run', cid: 'c-run', ts: Date.now(), content: 'Now write the summary section.' })
    running = true
    chats[0].running = true
    chats[0].updated_at = new Date().toISOString()
    system?.enqueue(encode({ type: 'chat_run_started', chatId: CHAT, chat_id: CHAT }))
  },
  reconcile() { system?.enqueue(encode({ type: 'chat_wait_changed', chatId: CHAT, chat_id: CHAT, source: 'owner_requests' })) },
  text(content) { reply += content; send({ type: 'text', content, text_item_id: 't1' }) },
  // The agent records a request (or the list otherwise changes): the server
  // list changes and the stream says so.
  ask(which = 'publish', { event = true } = {}) {
    const request = which === 'tone' ? tone : publish
    if (!open.some(entry => entry.id === request.id)) open = [...open, request]
    if (event) send({ type: 'owner_requests_changed', requests: open, hidden: false })
  },
  // The run ends: its reply is saved, then the stream says done (and closes).
  // `gap`: how long after the requests event the run's reply is saved and
  // done follows, as the server shows the requests before it finalizes.
  async end({ requestsEvent = 'none', gap = 0 } = {}) {
    if (requestsEvent === 'before') send({ type: 'owner_requests_changed', requests: open, hidden: false })
    if (gap) await new Promise(resolve => setTimeout(resolve, gap))
    messages.push({ role: 'assistant', id: 'a-run', ts: now - 110000, run_ended_ts: Date.now(), blocks: [{ type: 'text', content: reply }] })
    running = false
    chats[0].running = false
    chats[0].updated_at = new Date().toISOString()
    send({ type: 'text_final', content: reply, text_item_id: 't1' })
    send({ type: 'done', run_ended_ts: Date.now() })
    if (requestsEvent === 'after') send({ type: 'owner_requests_changed', requests: open, hidden: false })
    live?.close()
    live = null
  },
  // The run ends while the stream is down: the stream closes without done,
  // and the view reconnects (204, nothing running) and reads the chat again.
  endUnseen() {
    messages.push({ role: 'assistant', id: 'a-run', ts: now - 110000, run_ended_ts: Date.now(), blocks: [{ type: 'text', content: reply }] })
    running = false
    chats[0].running = false
    chats[0].updated_at = new Date().toISOString()
    live?.close()
    live = null
  },
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const path = parsed.pathname
  if (params.get('debug')) console.log('[[fetch', (options.method || 'GET'), path + parsed.search, messages.length, running)
  // Every response takes a little time, as it does over a real network.
  await new Promise(resolve => setTimeout(resolve, 20))
  if (path === `/api/chats/${CHAT}/messages` && (options.method || '').toUpperCase() === 'POST') {
    const body = typeof options.body === 'string' ? JSON.parse(options.body) : Object.fromEntries(options.body.entries())
    const row = { role: 'user', id: 'u-run', cid: body.cid, ts: Date.now(), content: body.content }
    messages.push(row)
    running = true
    chats[0].running = true
    return json({ status: 'started', answer_turn: 'new', message: row, requests: open, running: true }, 202)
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
        asked: { id: request.id, kind: request.kind, prompt: request.prompt, context: request.context, options: request.options },
      }
    })
    const row = {
      role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '',
      ts: Date.now(), cid: body.cid, owner_answers: answers,
    }
    messages.push(row)
    open = open.filter(entry => !ids.has(entry.id))
    running = true
    chats[0].running = true
    chats[0].updated_at = new Date().toISOString()
    return json({ status: 'started', answer_turn: 'new', message: row, requests: open }, 202)
  }
  if (path === '/api/events/system') {
    return new Response(new ReadableStream({ start(controller) {
      system = controller
      controller.enqueue(encode({ type: 'system_stream_open', subscriptionId: 'sub-1' }))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  }
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat })))
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/stream`) return running ? runningStream() : new Response(null, { status: 204 })
  if (/\/activity$/.test(path)) return json({ events: [], next_before: null })
  if (/\/compact-progress$/.test(path)) return json({ progress: null })
  if (path.startsWith('/api/apps/chat-artifacts/')) return json([])
  if (['/api/apps/', '/api/projects', '/api/projects/templates', '/api/shared-apps'].includes(path)) return json([])
  if (path === '/api/notifications/unread-count' || path === '/api/notifications/new-count') return json({ count: 0 })
  if (path === '/api/version') return json({ version: 'test', serving_source: 'platform', frontend_source: 'platform' })
  if (path === '/api/ready') return json({ ready: true, boot_id: 'boot-1' })
  if (path === '/api/owner/walkthrough') return json({ completed: true })
  if (path === '/api/auth/providers/status') return json({ providers: [] })
  if (path === '/api/models') return json({ providers: [], models: [] })
  return json({})
}

localStorage.setItem('token', 'fixture-token')

// Every frame from `start()` until `stop()`: each block of open requests (the
// live block, an answered record, a folded line), where it is in the list and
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
        const foot = document.querySelector('.chat__foot')?.getBoundingClientRect()
        return {
          kind: node.classList.contains('owner-requests-record') ? 'record' : node.classList.contains('owner-requests-row--aside') ? 'line'
            : node.querySelector('.owner-requests[data-collapsed], .owner-requests--collapsed') ? 'folded' : 'live',
          inList: list?.contains(node) ?? false,
          index: rows.indexOf(node),
          of: rows.length,
          top: view ? Math.round(box.top - view.top) : null,
          height: Math.round(box.height),
          aboveFoot: !!foot && box.height > 0 && box.bottom > (foot.top - 200) && box.bottom <= foot.top + 1,
          inView: !!view && box.height > 0 && box.bottom > view.top && box.top < view.bottom,
        }
      })
      this.frames.push({
        t: Math.round(performance.now()),
        scrollTop: scroller ? Math.round(scroller.scrollTop) : null,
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
