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
// `?provider=codex` opens a Codex chat. The answer's commit and the turn's end
// publish in the server's recorded order (ownerFakeServer.js), and while the
// turn runs a read returns its reply as saved so far, as the server persists
// it. All content is invented.
import { json, encode, eventStream, respond, respondStream, shellRead, systemStream, replayTurnEnd, replayAnswerCommit } from './ownerFakeServer.js'

const params = new URLSearchParams(location.search)
const answerDelay = Number(params.get('delay') || 150)
// `fail=1`: the first answers request fails (503) after its delay, so
// nothing is sent and the block shows the answers again.
let failNext = params.get('fail') === '1'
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
// `replied=1`: the owner first typed a reply to the approval, which its record
// shows and which left the approval open; the agent answered it.
if (params.get('replied') === '1') messages.push(
  { role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', cid: 'replied-1', ts: now - 560000, content: '',
    owner_block_run_id: 'a-ask', owner_answers: [{ key: publish.key, kind: publish.kind, prompt: publish.prompt, text: 'Who gets the email?', left_open: true,
      asked: { id: publish.id, kind: publish.kind, prompt: publish.prompt, options: publish.options, asking_run_id: 'a-ask' } }] },
  { role: 'assistant', id: 'a-replied', ts: now - 550000, run_ended_ts: now - 540000, blocks: [{ type: 'text', content: 'Only the people who subscribed.' }] })
let open = params.get('one') === '1' ? [publish]
  : params.get('several') ? [publish, tone, areas, title] : [publish, tone, title]
let running = false
let finished = false
let requestsVersion = 1
// The server's block site: the latest finished reply.
let blockRunId = params.get('replied') === '1' ? 'a-replied' : 'a-ask'

// The running reply as the server has saved it so far: its text once some
// has streamed, never its end.
const PARTIAL = 'Publishing the notes now with the title you chose. '
const saved = () => (running && firstTextSent
  ? [...messages, { role: 'assistant', id: 'a-answer', ts: answeredAt, blocks: [{ type: 'text', content: PARTIAL }] }]
  : messages)
const detail = () => ({
  ...chats[0], messages: saved(), offset: 0, total: saved().length,
  // As the server reports it, an ended run keeps its id with its final status.
  run_id: running || finished ? 'a-answer' : null, run_status: running ? 'running' : finished ? 'completed' : null,
  runtime_revision: running ? 5 : finished ? 6 : 3,
  active_assistant_message_id: running ? 'a-answer' : null, goal: null, handoff: null, pending_messages: [], pending_question_id: null,
  waits: [], background_helpers: [], owner_requests: open, owner_block_run_id: blockRunId,
  owner_requests_version: requestsVersion, running,
})
const runtime = () => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail()
  return rest
}

const nativeFetch = window.fetch.bind(window)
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
const system = systemStream()
let firstTextSent = false
let answeredAt = 0
window.compactReads = 0
// A reconnect catches up on what the turn has sent, as the server's
// snapshot does; the script's later events go to whichever stream is open.
const sent = []
const quietStream = () => eventStream(controller => {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: [], assistant_message_id: 'a-answer' }))
  for (const event of sent) controller.enqueue(encode(event))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
  // Once per turn: a reconnect does not restart the script.
  if (streamOpens.length) return
  streamOpens.push(Date.now())
  for (const { kind, at } of script) {
    setTimeout(() => {
      if (kind === 'text') firstTextSent = true
      for (const event of scriptEvents[kind]()) {
        sent.push(event)
        live?.enqueue(encode(event))
      }
    }, at)
  }
})

// The turn ends, in the server's order: its close saves the reply (the
// streamed words, or `?canonicalWording=1` a corrected final wording) and
// moves the block site to it, then done.
window.endTurn = () => {
  const endedAt = Date.now()
  const final = { role: 'assistant', id: 'a-answer', ts: endedAt - 1000, run_ended_ts: endedAt, blocks: firstTextSent
    ? [{ type: 'text', content: params.get('canonicalWording') === '1' ? 'The canonical reply uses corrected wording.' : PARTIAL }] : [] }
  const stream = live
  live = null
  return replayTurnEnd({
    chatId: CHAT, runId: 'a-answer', endedAt, shows: false, show() {},
    finish() {
      messages.push(final)
      blockRunId = 'a-answer'
      requestsVersion += 1
      running = false
      finished = true
      chats[0].running = false
    },
    projection: () => ({ requests: open, hidden: false, block_run_id: blockRunId, requests_version: requestsVersion }),
    chat: event => stream?.enqueue(encode(event)),
    system: system.send,
    closeStream: () => stream?.close(),
  })
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const method = (options.method || input?.method || 'GET').toUpperCase()
  const path = parsed.pathname
  if (path === `/api/chats/${CHAT}/input-requests/answers` && method === 'POST') {
    if (failNext) {
      failNext = false
      return respond(() => json({ detail: 'Möbius could not save those answers.' }, 503), answerDelay)
    }
    return respond(() => answer(JSON.parse(options.body)), answerDelay)
  }
  // Every other response takes a little time, as it does over a real network;
  // the started turn's own reads `?start` more.
  const latency = 20 + (running && path.startsWith(`/api/chats/${CHAT}`) ? startDelay : 0)
  if (path === `/api/chats/${CHAT}/stream`) return respondStream(() => (running ? quietStream() : new Response(null, { status: 204 })), latency)
  return respond(() => serve(path, parsed), latency)
}

// The answers' commit: the saved row, the turn it starts, and what the server
// publishes before its 202.
async function answer(body) {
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
    ts: Date.now(), cid: body.cid, owner_answers: answers, owner_block_run_id: body.answer_site_run_id || blockRunId,
    ...(unanswered.length ? { owner_unanswered: unanswered } : {}),
  }
  messages.push(row)
  open = open.filter(entry => !ids.has(entry.id))
  requestsVersion += 1
  running = true
  answeredAt = Date.now()
  await replayAnswerCommit({ chatId: CHAT, runId: 'a-answer', system: system.send,
    projection: () => ({ requests: open }) })
  return json({ status: 'started', answer_turn: 'new', message: row, requests: open,
    block_run_id: blockRunId, requests_version: requestsVersion }, 202)
}

function serve(path, parsed) {
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat, running })))
  if (path === `/api/chats/${CHAT}`) {
    if (parsed.searchParams.get('compact') === '1') window.compactReads += 1
    return json(detail())
  }
  if (path === `/api/chats/${CHAT}/runtime`) return json(runtime())
  return shellRead(path) || json({})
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
        // The block's card, or the record's that replaces it.
        cardHeight: (liveCard || list?.querySelector('.owner-requests-record > .owner-requests'))
          ? Math.round((liveCard || list.querySelector('.owner-requests-record > .owner-requests')).getBoundingClientRect().height) : null,
        toneMarkDocTop: toneMark && scroller ? Math.round(toneMark.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop) : null,
        toneMarkCount: [...document.querySelectorAll('.owner-requests-row--aside')]
          .filter(node => node.textContent.includes('How formal should the release notes read?')).length,
        arrow: !!document.querySelector('.chat__jump-latest'),
        bottomGap: scroller ? Math.round(scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop) : null,
        toneVisible: !!document.querySelector('.owner-requests-row [data-request-id="r-tone"]'),
        record: !!document.querySelector('.owner-requests-record [data-request-id="r-publish"]'),
        publishState: document.querySelector('.owner-requests-row [data-request-id="r-publish"]')?.dataset.state || null,
        records: list?.querySelectorAll('.owner-requests-record [data-request-id="r-publish"]').length ?? 0,
        publishOpacity: (() => {
          const node = list?.querySelector(':is(.owner-requests-row, .owner-requests-record) [data-request-id="r-publish"]')
          return node ? getComputedStyle(node).opacity : null
        })(),
        titleVisible: !!document.querySelector('.owner-requests-row [data-request-id="r-title"]'),
        titleOnScreen: (() => {
          const node = document.querySelector('.owner-requests-row [data-request-id="r-title"] textarea')
          const box = node?.getBoundingClientRect()
          const view = scroller?.getBoundingClientRect()
          return !!box && !!view && box.top >= view.top && box.bottom <= view.bottom
        })(),
        titleFocused: !!document.activeElement?.closest?.('.owner-requests-row [data-request-id="r-title"]'),
        error: list?.querySelector('.owner-requests-row .owner-requests__error')?.textContent || '',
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
