// The real App over an in-page fake backend, opened on a chat whose last
// reply asks the owner three things (the block of open requests, with that
// reply's footer below it). Submitting the block starts a turn whose stream
// stays open and quiet, so the turn shows its Thinking row. `?delay=<ms>`
// is how long the answers request takes, `?start=<ms>` how long the started
// turn's own reads (its stream, the chat's runtime) take to answer: a slow
// start. `?script=<kind>@<ms>,...` has the started turn's stream then send
// events that long after it opens: `thinking` (a streamed thought), `tool`
// (a running command), `longtool` (one whose label wraps), `compact` (a
// compaction notice) and `text` (the reply's first words), so the turn's
// first rows before its text can be read frame by frame.
// `?provider=codex` opens a Codex chat. All content is invented.
const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { 'Content-Type': 'application/json' },
})
const params = new URLSearchParams(location.search)
const answerDelay = Number(params.get('delay') || 150)
const startDelay = Number(params.get('start') || 0)
const script = (params.get('script') || '').split(',').filter(Boolean).map(step => {
  const [kind, at] = step.split('@')
  return { kind, at: Number(at || 0) }
})
const CHAT = 'asks'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chats = [{
  id: CHAT, title: 'Release notes', created_at: iso(3600000), updated_at: iso(60000),
  running: false, has_messages: true, provider: params.get('provider') || 'claude', model: null,
}]
const para = 'The changelog lists every merged change since the winter release, grouped by area, and the style guide asks for short sentences, plain words and product names in full. '
const messages = []
for (let i = 0; i < 8; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Draft part ${i + 1} of the release notes, please.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
}
messages.push({ role: 'user', id: 'u-ask', cid: 'c-ask', ts: now - 600000, content: 'Please get them ready and published.' })
messages.push({ role: 'assistant', id: 'a-ask', ts: now - 590000, run_ended_ts: now - 580000, blocks: [
  { type: 'tool', tool: 'WebSearch', status: 'done', input: { query: 'release notes style guide' }, sources: [
    { url: 'https://example.com/style-guide', title: 'Release notes style guide' },
    { url: 'https://docs.example.org/changelog', title: 'Changelog conventions' }] },
  { type: 'text', content: 'The notes are ready and match the style guide. Three things are yours; they are below.' },
] })

const publish = { id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
  prompt: 'Publish the release notes to the public site?', context: 'Publishing emails the subscriber list.', options: [
    { id: '0', label: 'Publish', description: 'Post them now and email subscribers.' },
    { id: '1', label: 'Not now', description: 'Keep them as a draft.' }] }
const tone = { id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal should the release notes read?', options: [
  { id: '0', label: 'Plain and friendly', description: 'Short sentences, no jargon.' },
  { id: '1', label: 'Formal', description: 'Full sentences, product names in full.' }] }
const title = { id: 'r-title', key: 'title', kind: 'question', revision: 1, prompt: 'What should the announcement be called?', options: [] }
// `?several=1` adds a question that takes several answers.
const areas = { id: 'r-areas', key: 'areas', kind: 'question', revision: 1, multiple: true, prompt: 'Which areas should the notes cover?', options: [
  { id: '0', label: 'Editor' }, { id: '1', label: 'Sync' }, { id: '2', label: 'Sharing' }] }
let open = params.get('several') ? [publish, tone, areas, title] : [publish, tone, title]
let running = false

const detail = () => ({
  ...chats[0], messages, offset: 0, total: messages.length,
  run_id: running ? 'run-answer' : null, run_status: running ? 'running' : null, runtime_revision: running ? 5 : 3,
  active_assistant_message_id: running ? 'a-answer' : null, goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: open, running,
})
const runtime = () => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail()
  return rest
}

const nativeFetch = window.fetch.bind(window)
const encode = event => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`)
// The started turn's stream as the server opens it: an empty snapshot of the
// new reply, the end of catch-up, then the scripted events (by default
// nothing: the agent is still starting).
const scriptEvents = {
  thinking: () => [{ type: 'thinking', content: 'Reading the answers before publishing. ', segment_id: 's1', ts: Date.now() }],
  tool: () => [{ type: 'tool_start', tool: 'Bash', tool_use_id: 't1', input: { command: 'ls notes', description: 'List the notes' } }],
  longtool: () => [{ type: 'tool_start', tool: 'Bash', tool_use_id: 't2', input: {
    command: 'publish-notes --site public --notify subscribers --title "Spring release" --tone plain',
    description: 'Publish the spring release notes to the public site and email every subscriber on the list with the plain and friendly tone',
  } }],
  compact: () => [{ type: 'context_compacted', provider: 'claude', trigger: 'auto' }],
  text: () => [{ type: 'text', content: 'Publishing the notes now with the title you chose. ', text_item_id: 'x1' }],
}
const streamOpens = []
let live = null
const quietStream = () => new Response(new ReadableStream({ start(controller) {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [], assistant_message_id: 'a-answer' }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
  // Once per turn: a reconnect does not replay the script.
  if (streamOpens.length) return
  streamOpens.push(Date.now())
  for (const { kind, at } of script) {
    setTimeout(() => { for (const event of scriptEvents[kind]()) controller.enqueue(encode(event)) }, at)
  }
} }), { headers: { 'Content-Type': 'text/event-stream' } })
// The started turn ends: its reply is saved, then the stream says done.
window.endTurn = () => {
  const content = 'Thanks, the notes go out as you chose.'
  messages.push({ role: 'assistant', id: 'a-answer', ts: Date.now(), run_ended_ts: Date.now(), blocks: [{ type: 'text', content }] })
  running = false
  const send = event => live?.enqueue(encode({ assistant_message_id: 'a-answer', ...event }))
  send({ type: 'text', content, text_item_id: 't1' })
  send({ type: 'text_final', content, text_item_id: 't1' })
  send({ type: 'done', run_ended_ts: Date.now() })
  live?.close()
  live = null
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const method = (options.method || input?.method || 'GET').toUpperCase()
  const path = parsed.pathname
  if (path === `/api/chats/${CHAT}/input-requests/answers` && method === 'POST') {
    const body = JSON.parse(options.body)
    await new Promise(resolve => setTimeout(resolve, answerDelay))
    const ids = new Set(body.answers.map(item => item.request_id))
    const answers = body.answers.map(item => {
      const request = open.find(entry => entry.id === item.request_id)
      const labels = (item.selected || []).map(id => request.options.find(option => option.id === id)?.label)
      return {
        key: request.key, kind: request.kind, prompt: request.prompt,
        ...(labels.length ? { selected: labels, chosen: item.selected } : {}), ...(item.text ? { text: item.text } : {}),
        asked: { id: request.id, kind: request.kind, prompt: request.prompt, context: request.context, options: request.options, ...(request.multiple ? { multiple: true } : {}) },
      }
    })
    const unanswered = open.filter(entry => !ids.has(entry.id))
      .map(entry => ({ id: entry.id, kind: entry.kind, prompt: entry.prompt, context: entry.context, options: entry.options, ...(entry.multiple ? { multiple: true } : {}) }))
    const row = {
      role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '',
      ts: Date.now(), cid: body.cid, owner_answers: answers, ...(unanswered.length ? { owner_unanswered: unanswered } : {}),
    }
    messages.push(row)
    open = open.filter(entry => !ids.has(entry.id))
    running = true
    return json({ status: 'started', answer_turn: 'new', message: row, requests: open }, 202)
  }
  // Every other response takes a little time, as it does over a real network.
  await new Promise(resolve => setTimeout(resolve, 20))
  if (running && path.startsWith(`/api/chats/${CHAT}`)) await new Promise(resolve => setTimeout(resolve, startDelay))
  if (path === '/api/events/system') {
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(encode({ type: 'system_stream_open', subscriptionId: 'sub-1' }))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  }
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat, running })))
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  if (path === `/api/chats/${CHAT}/stream`) {
    return running ? quietStream() : new Response(null, { status: 204 })
  }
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

// Every frame from `start()` until `stop()`: the block's top (or the answered
// record's, once it replaces it) relative to the scroller, and which rows sit
// below it.
window.blockFrames = {
  frames: [],
  start() {
    this.frames = []
    this.running = true
    const tick = () => {
      if (!this.running) return
      const block = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
        || document.querySelector('.owner-requests-record')
      const scroller = block?.closest('.chat__scroll')
      const list = block?.closest('.chat__list')
      this.frames.push({
        t: Math.round(performance.now()),
        top: block && scroller ? Math.round(block.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
        scrollTop: scroller ? Math.round(scroller.scrollTop) : null,
        scrollHeight: scroller?.scrollHeight ?? null,
        tail: list ? [...list.children].slice(-4).map(node => `${node.className.replace(/chat__msg--assistant |chat__msg /g, '')}:${Math.round(node.getBoundingClientRect().height)}`) : [],
        footer: !!document.querySelector('.chat__reply--foot'),
        thinking: !!document.querySelector('.chat__msg--pending-reply'),
        mode: scroller?.dataset.scrollMode || null,
        clientHeight: scroller?.clientHeight ?? null,
        // The turn's first text: a reply below the block with prose in it.
        text: !!block && !!list?.querySelector(':is(.owner-requests-row, .owner-requests-record) ~ .chat__reply .chat__text'),
        sent: !!document.querySelector('.owner-requests-row .qcard--sent, .owner-requests-row [data-sent="true"]'),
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
