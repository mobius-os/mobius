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
  { type: 'activity', activity_id: '17:0:2', message_index: 17, start: 0, end: 2,
    entries: [{ idx: 0, item: { type: 'tool', tool: 'WebSearch', status: 'done' } },
      { idx: 1, item: { type: 'tool', tool: 'mcp__mobius_control__owner_input', status: 'done' } }],
    tool_count: 2 },
  { type: 'text', content: 'The notes are ready and match the style guide. Three things are yours; they are below.' },
] })
if (params.get('oldMark') === '1' || params.get('oldMarkSame') === '1') messages.push({ role: 'user', hidden: true, kind: 'continuation',
  continuation_reason: 'owner_request_closed', cid: 'closed-old', ts: now - 570000,
  owner_answers: [], owner_unanswered: [{ id: 'r-old', kind: 'question', prompt: 'Who is the audience?', asking_run_id: params.get('oldMarkSame') === '1' ? 'a-ask' : 'a1' }],
  owner_block_run_id: params.get('oldMarkSame') === '1' ? 'a-ask' : 'a1', content: '' })

const publish = { id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
  asking_run_id: 'a-ask',
  prompt: 'Publish the release notes to the public site?', context: 'Publishing emails the subscriber list.', options: [
    { id: '0', label: 'Publish', description: 'Post them now and email subscribers.' },
    { id: '1', label: 'Not now', description: 'Keep them as a draft.' }] }
const tone = { id: 'r-tone', key: 'tone', kind: 'question', revision: 1, asking_run_id: 'a-ask', prompt: 'How formal should the release notes read?', options: [
  { id: '0', label: 'Plain and friendly', description: 'Short sentences, no jargon.' },
  { id: '1', label: 'Formal', description: 'Full sentences, product names in full.' }] }
const title = { id: 'r-title', key: 'title', kind: 'question', revision: 1, asking_run_id: 'a-ask', prompt: 'What should the announcement be called?', options: [] }
const areas = { id: 'r-areas', key: 'areas', kind: 'question', revision: 1, multiple: true, asking_run_id: 'a-ask',
  prompt: 'Which areas should the notes cover?', options: [
    { id: '0', label: 'Editor' }, { id: '1', label: 'Sync' }, { id: '2', label: 'Sharing' }] }
let open = params.get('one') === '1' ? [publish]
  : params.get('several') ? [publish, tone, areas, title] : [publish, tone, title]
let running = false
let finished = false
let requestsVersion = 1

const detail = () => ({
  ...chats[0], messages, offset: 0, total: messages.length,
  // As the server reports it, an ended run keeps its id with its final status.
  run_id: running || finished ? 'a-answer' : null, run_status: running ? 'running' : finished ? 'completed' : null,
  runtime_revision: running ? 5 : finished ? 6 : 3,
  active_assistant_message_id: running ? 'a-answer' : null, goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: open, owner_block_run_id: 'a-ask',
  owner_requests_version: requestsVersion, running,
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
  question: () => [{ type: 'question', question_id: 'probe-card', message: 'A visible closing explanation.',
    questions: [{ question: 'Proceed?', options: [{ label: 'Yes' }] }] }],
}
const streamOpens = []
let live = null
let system = null
let firstTextSent = false
// With `?persistDelay=<ms>`, the ended reply is saved that long after the
// first transcript read that follows the run's end, so that read always sees
// the reply unsaved (or, with `?stalePartial=1`, saved only as a partial),
// however long a busy browser takes to send it.
let persistAfterRead = null
window.compactReads = 0
window.staleCompactReads = 0
window.partialCompactReads = 0
const quietStream = () => new Response(new ReadableStream({ start(controller) {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [], assistant_message_id: 'a-answer' }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
  // Once per turn: a reconnect does not replay the script.
  if (streamOpens.length) return
  streamOpens.push(Date.now())
  for (const { kind, at } of script) {
    setTimeout(() => {
      if (kind === 'text') firstTextSent = true
      for (const event of scriptEvents[kind]()) controller.enqueue(encode(event))
    }, at)
  }
} }), { headers: { 'Content-Type': 'text/event-stream' } })

window.endTurn = () => {
  running = false
  finished = true
  chats[0].running = false
  // One run end, as the backend projects it onto both the saved row and done.
  const endedAt = Date.now()
  const saved = { role: 'assistant', id: 'a-answer', ts: endedAt - 1000,
    run_ended_ts: endedAt, blocks: firstTextSent
      ? [{ type: 'text', content: params.get('canonicalWording') === '1'
        ? 'The canonical reply uses corrected wording.' : 'Publishing the notes now with the title you chose. ' }] : [] }
  const persistDelay = Number(params.get('persistDelay') || 0)
  if (persistDelay && params.get('stalePartial') === '1') {
    const at = messages.length
    messages.push({ role: 'assistant', id: 'a-answer', ts: saved.ts,
      blocks: [{ type: 'text', content: 'Publishing' }] })
    persistAfterRead = () => setTimeout(() => { messages[at] = saved }, persistDelay)
  } else if (persistDelay) persistAfterRead = () => setTimeout(() => messages.push(saved), persistDelay)
  else messages.push(saved)
  live?.enqueue(encode({ type: 'done', run_ended_ts: endedAt }))
  live?.close()
  live = null
  setTimeout(() => system?.enqueue(encode({ type: 'chat_run_finished', chatId: CHAT, chat_id: CHAT, run_id: 'a-answer' })), 50)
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
        asked: { id: request.id, kind: request.kind, prompt: request.prompt, context: request.context, asking_run_id: request.asking_run_id,
          options: request.options, ...(request.multiple ? { multiple: true } : {}) },
      }
    })
    const unanswered = open.filter(entry => !ids.has(entry.id))
      .map(entry => ({ id: entry.id, kind: entry.kind, prompt: entry.prompt, context: entry.context, asking_run_id: entry.asking_run_id,
        options: entry.options, ...(entry.multiple ? { multiple: true } : {}) }))
    const row = {
      role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '',
      ts: Date.now(), cid: body.cid, owner_answers: answers, owner_block_run_id: body.answer_site_run_id || 'a-ask',
      ...(unanswered.length ? { owner_unanswered: unanswered } : {}),
    }
    messages.push(row)
    open = open.filter(entry => !ids.has(entry.id))
    requestsVersion += 1
    running = true
    return json({ status: 'started', answer_turn: 'new', message: row, requests: open,
      block_run_id: 'a-ask', requests_version: requestsVersion }, 202)
  }
  // Every other response takes a little time, as it does over a real network.
  await new Promise(resolve => setTimeout(resolve, 20))
  if (running && path.startsWith(`/api/chats/${CHAT}`)) await new Promise(resolve => setTimeout(resolve, startDelay))
  if (path === '/api/events/system') {
    return new Response(new ReadableStream({ start(controller) {
      system = controller
      controller.enqueue(encode({ type: 'system_stream_open', subscriptionId: 'sub-1' }))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  }
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat, running })))
  if (path === `/api/chats/${CHAT}`) {
    if (parsed.searchParams.get('compact') === '1') {
      window.compactReads += 1
      if (!messages.some(message => message.id === 'a-answer')) window.staleCompactReads += 1
      if (messages.some(message => message.id === 'a-answer' && !message.run_ended_ts)) window.partialCompactReads += 1
      persistAfterRead?.()
      persistAfterRead = null
    }
    return json(detail())
  }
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
      const submit = block?.querySelector('.qcard__submit')
      const answered = list?.querySelector(':is(.owner-requests-row, .owner-requests-record) [data-request-id="r-publish"]')
      const answeredTitle = list?.querySelector(':is(.owner-requests-row, .owner-requests-record) [data-request-id="r-title"]')
      const liveCard = list?.querySelector('.owner-requests-row:not(.owner-requests-row--aside) > .owner-requests')
      const liveRow = liveCard?.parentElement
      const toneMark = [...(list?.querySelectorAll('.owner-requests-row--aside') || [])]
        .find(node => node.textContent.includes('How formal should the release notes read?'))
      const topOf = id => {
        const node = block?.querySelector(`[data-request-id="${id}"]`)
        return node && scroller ? Math.round(node.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null
      }
      this.frames.push({
        t: Math.round(performance.now()),
        top: block && scroller ? Math.round(block.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
        publishTop: topOf('r-publish'), titleTop: topOf('r-title'),
        answeredDocTop: answered && scroller ? Math.round(answered.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop) : null,
        titleDocTop: answeredTitle && scroller ? Math.round(answeredTitle.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop) : null,
        afterCardGap: liveCard && liveRow?.nextElementSibling
          ? Math.round(liveRow.nextElementSibling.getBoundingClientRect().top - liveCard.getBoundingClientRect().bottom) : null,
        submitTop: submit && scroller ? Math.round(submit.getBoundingClientRect().top - scroller.getBoundingClientRect().top) : null,
        marks: scroller ? [...document.querySelectorAll('.owner-requests-row--aside')]
          .map(node => Math.round(node.getBoundingClientRect().top - scroller.getBoundingClientRect().top)) : [],
        scrollTop: scroller ? Math.round(scroller.scrollTop) : null,
        scrollHeight: scroller?.scrollHeight ?? null,
        tail: list ? [...list.children].slice(-4).map(node => `${node.className.replace(/chat__msg--assistant |chat__msg /g, '')}:${Math.round(node.getBoundingClientRect().height)}`) : [],
        footer: !!document.querySelector('.chat__reply--foot'),
        thinking: !!document.querySelector('.chat__msg--pending-reply'),
        mode: scroller?.dataset.scrollMode || null,
        clientHeight: scroller?.clientHeight ?? null,
        // The turn's first text: a reply below the block with prose in it.
        text: !!block && !!list?.querySelector(':is(.owner-requests-row, .owner-requests-record) ~ .chat__reply .chat__text'),
        streamText: document.body.textContent.includes('Publishing the notes now'),
        textSent: firstTextSent,
        sent: submit?.textContent?.trim() === 'Submitted',
        heldCard: !!list?.querySelector('.owner-requests--held'),
        toneVisible: !!document.querySelector('.owner-requests-row [data-request-id="r-tone"]'),
        toneMark: [...document.querySelectorAll('.owner-requests-row--aside')]
          .some(node => node.textContent.includes('How formal should the release notes read?')),
        toneMarkAfterAnswer: !!toneMark && !!answered
          && !!(answered.closest('.owner-requests-row, .owner-requests-record')
            ?.compareDocumentPosition(toneMark) & Node.DOCUMENT_POSITION_FOLLOWING),
        questionMessageText: !!list?.querySelector(':is(.owner-requests-row, .owner-requests-record) ~ .chat__reply .chat__text')
          ?.textContent?.includes('A visible closing explanation.'),
        replyTextVisible: !!list?.textContent?.includes('Publishing the notes now'),
        openBlockAfterReply: (() => {
          const openRow = list?.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
          const reply = [...(list?.querySelectorAll('.chat__reply') || [])]
            .find(node => node.textContent.includes('Publishing the notes now'))
          return !!openRow && !!reply && !!(reply.compareDocumentPosition(openRow) & Node.DOCUMENT_POSITION_FOLLOWING)
        })(),
        oldMark: [...document.querySelectorAll('.owner-requests-row--aside')]
          .some(node => node.textContent.includes('Who is the audience?')),
      })
      requestAnimationFrame(tick)
    }
    tick()
  },
  stop() { this.running = false; return this.frames },
}

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
