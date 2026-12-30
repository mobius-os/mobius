// The real App over an in-page fake backend, for the owner's block across a
// restart and a wake-up. A chat at rest whose last reply asked a question
// (`?restart=1`: and a restart). `window.turn` drives turns the owner did not
// start (a resume after a restart, a helper's result): `start(id)`,
// `text(words)`, `ask(request)` (the run asks a new question, shown at its
// end) and `end()`. `window.server` is the platform: `restart()` parks the
// running turn (its reply saved, the block site moved to it), drops every
// stream and answers nothing until `up()`, which settles a pressed restart
// and starts the resumed turn `up('id')` names. A Restart now press is
// recorded as the server projects it (`project_restart_records`): in the
// record of the answers sent just before it, or, pressed alone, in its own. `?lose=1`: an answer is saved
// but its response is lost, as a restart's drain loses it (`&withdrawn=1`:
// not saved, its question withdrawn meanwhile). An answer given while a turn
// runs waits in the chat's queue, as on the server, until that turn ends and
// its own starts. `?approval=1`: the reply asked for an approval instead;
// `?waiting=1`: the chat is opened with that approval already given and
// waiting. `window.server.changed()` announces that something else about the
// chat changed (every reader reads it again), and `window.server.readDelay` is
// how long a read of the chat takes, returning the chat as it was when asked;
// `answerDelay` is how long after an answer's commit its response arrives.
// All content is invented.
// The turn's end and the answer's commit publish in the server's recorded
// order (ownerFakeServer.js).
import { json, encode, eventStream, respond, shellRead, systemStream, replayTurnEnd, replayAnswerCommit } from './ownerFakeServer.js'

const params = new URLSearchParams(location.search)
const CHAT = 'restart'
const now = Date.now()
const chat = { id: CHAT, title: 'Release notes', created_at: new Date(now - 3600000).toISOString(),
  updated_at: new Date(now - 60000).toISOString(), running: false, has_messages: true, provider: 'claude', model: null }
// Another chat to go to and come back from.
const other = { id: 'other', title: 'Other chat', created_at: chat.created_at, updated_at: new Date(now - 120000).toISOString(),
  running: false, has_messages: true, provider: 'claude', model: null }
const para = 'The changelog lists every merged change since the winter release, grouped by area, in short sentences. '
const tone = { asking_run_id: 'a-ask', id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal should the release notes read?', options: [
  { id: '0', label: 'Plain and friendly' }, { id: '1', label: 'Formal' }] }
const restartRequest = { asking_run_id: 'a-ask', id: 'r-restart', key: 'restart', kind: 'restart', revision: 1,
  prompt: 'Restart Möbius now to load the change?', options: [] }
const publish = { asking_run_id: 'a-ask', id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
  prompt: 'Publish the release notes to the public site?', options: [
    { id: '0', label: 'Publish', description: 'Post them now.' }, { id: '1', label: 'Not now', description: 'Keep them as a draft.' }] }
// `items=N` (holdsStill): N short requests are open instead, below a longer
// conversation; `long=1` also makes the reply that asked them a long one.
const itemCount = Number(params.get('items') || 0)
const items = Array.from({ length: itemCount }, (_, i) => ({ ...publish, id: `r-p${i}`, key: `p${i}`, action_key: `site:p${i}`,
  kind: i % 2 ? 'question' : 'approval', prompt: `Item ${i}: publish part ${i} of the notes to the public site now?` }))
const messages = []
for (let i = 0; i < (itemCount ? 22 : 6); i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Draft part ${i + 1} of the release notes, please.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
}
messages.push({ role: 'user', id: 'u-ask', cid: 'c-ask', ts: now - 600000, content: 'Get the notes ready; ask me what you need.' })
messages.push({ role: 'assistant', id: 'a-ask', ts: now - 590000, run_ended_ts: now - 580000, blocks: [
  { type: 'text', content: params.get('long') === '1' ? `${para.repeat(6)}\n\n`.repeat(6) : 'The notes are drafted. One thing is yours, below.' }] })

const state = { open: itemCount ? items : params.get('approval') === '1' ? [publish] : params.get('restart') === '1' ? [tone, restartRequest] : [tone], queued: [], site: 'a-ask', version: 1,
  running: false, runId: null, reply: '', asked: [], down: false, pressed: null, runUpdates: 13 }
const lose = params.get('lose') === '1'
// `withdrawn=1` (with `lose`): the answers never commit; meanwhile the agent
// withdraws the question answered (its closure record written), and the
// response is lost all the same.
const withdrawn = params.get('withdrawn') === '1'
window.calls = { answers: 0, restarts: 0 }
// Each answer's own turn: `a-answer`, then `a-answer-2` and so on.
let answerTurns = 0
const nextAnswerRun = () => ((answerTurns += 1) === 1 ? 'a-answer' : `a-answer-${answerTurns}`)

const mail = []
// Durable waits (`window.turn.arm/fire/stop`), kept as the server keeps them:
// armed or fired they are owed (`waits`); a turn takes every fired one at its
// provider entry, a moment after its start (`turn_results`), and its line
// then leads that turn's reply. A turn that ends takes them off the owed list
// unless it was cut off.
const waits = []
// A run keeps its id as its reply is cut into parts by the answers it takes.
const runOf = id => String(id).split(':assistant:')[0]
const carriedNow = wait => state.running && wait.runs.includes(runOf(state.runId))
const WAIT_ENTRY_MS = 80
const waitLine = (wait, woke) => ({ id: wait.id, description: wait.description, condition_owner: 'Checks', status: wait.status,
  woke_answer: woke, delivery_pending: woke && !wait.done && !carriedNow(wait),
  result_disposition: null, checks_count: 1, duration_seconds: 65 })
const turnResults = () => {
  const carried = waits.filter(wait => !wait.done && carriedNow(wait))
  return carried.length ? { run_id: runOf(state.runId), carried: carried.map(wait => wait.id),
    wait_summaries: carried.filter(wait => wait.runs[0] === runOf(state.runId)).map(wait => waitLine(wait, true)) } : null
}
const owedWaits = () => waits.filter(wait => !wait.done).map(wait => ({ id: wait.id, description: wait.description, kind: 'command', command: 'true',
  condition_owner: 'Checks', status: wait.status, can_withdraw: true, delivery_pending: wait.status === 'met', resume_blocker: null,
  checks_count: 1, interval_secs: 60, next_check_at: null, deadline_at: null }))
const takeWaits = runId => {
  if (!waits.some(wait => wait.status === 'met' && !wait.done)) return
  setTimeout(() => {
    if (!state.running || runOf(state.runId) !== runId) return
    for (const wait of waits) if (wait.status === 'met' && !wait.done) wait.runs.push(runId)
    window.server.changed()
  }, WAIT_ENTRY_MS)
}
const nativeFetch = window.fetch.bind(window)
const system = systemStream()
let live = null
let takes = 1
const send = event => live?.enqueue(encode({ assistant_message_id: state.runId, ...event }))
const projection = () => ({ requests: state.open, hidden: false, block_run_id: state.site, requests_version: state.version })
const runStream = () => eventStream(controller => {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', assistant_message_id: state.runId,
    items: state.reply ? [{ type: 'text', content: state.reply, text_item_id: `t-${state.runId}` }] : [] }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
})
// `runUpdates` is the server's runtime_revision: the id of the chat's latest
// run lifecycle row, written at every start and close, so it only rises. The
// client keeps the newest revision it has read and drops an older one.
const begin = id => {
  Object.assign(state, { running: true, runId: id, reply: '', asked: [] })
  state.runUpdates += 1
  chat.running = true
  chat.updated_at = new Date().toISOString()
  takeWaits(id)
}
// A run leaves running: its reply is saved and the block site moves to it,
// with a version bump, as the server does.
const close = ({ cut = false } = {}) => {
  if (!cut) for (const wait of waits) if (wait.runs.includes(runOf(state.runId))) wait.done = true
  const reply = { role: 'assistant', id: state.runId, ts: Date.now() - 500, run_ended_ts: Date.now(),
    blocks: state.reply ? [{ type: 'text', content: state.reply }] : [] }
  messages.push(reply)
  state.site = state.runId
  state.version += 1
  state.running = false
  state.runUpdates += 1
  chat.running = false
  chat.updated_at = new Date().toISOString()
  return reply
}

window.turn = {
  start(id) {
    begin(id)
    system.send({ type: 'chat_run_started', chatId: CHAT, chat_id: CHAT, run_id: id })
  },
  text(words) {
    state.reply += words
    send({ type: 'text', content: words, text_item_id: `t-${state.runId}` })
  },
  // The turn's next step: it takes a waiting answer first, then writes.
  step(words) {
    if (state.queued.length && live) window.turn.take()
    window.turn.text(words)
  },
  // The running turn takes the waiting answer: the server seals what is
  // written so far above it (nothing, when nothing is), and the reply goes on below.
  // A read can tell the page so `late` ms before its stream does.
  take(late = 0) {
    const rows = state.queued.map(row => ({ ...row, steered: true, steered_owner: false }))
    const [sealed, id] = [state.reply, state.runId]
    const parts = sealed ? [{ type: 'text', content: sealed }] : []
    messages.push(...(sealed ? [{ role: 'assistant', id, ts: Date.now() - 500, blocks: parts }] : []), ...rows)
    Object.assign(state, { queued: [], reply: '', runId: `${runOf(id)}:assistant:${takes += 1}` })
    const cut = encode({ type: 'steered_into_turn', pending_revision: 9, messages: rows, assistant_message_id: id,
      sealed_items: parts, next_assistant_message_id: state.runId, items: [] })
    if (!late) return live.enqueue(cut)
    window.server.changed()
    setTimeout(() => live?.enqueue(cut), late)
  },
  // Another agent's message to this chat, placed as the server places it: at
  // the running reply's end, or by its time alone while nothing is written.
  mail(id) {
    const position = state.running && state.reply
      ? { assistant_message_id: state.runId, block_index: 0, text_offset: state.reply.length } : null
    mail.unshift({ id: `peer:${id}`, message_id: id, type: 'peer_message', kind: 'note', sender_chat_id: 'other', sender_name: 'Other chat',
      recipient_chat_id: CHAT, recipient_name: 'Release notes', broadcast: false, delivery: 'next_turn', body: `Message ${id}.`,
      created_at: new Date().toISOString().replace('Z', ''), display_position: position })
    system.send({ type: 'agent_coordination_message', senderChatId: 'other', recipientChatIds: [CHAT], broadcast: false })
  },
  // The agent waits for something; it ends (and wakes the chat when nothing
  // runs); or the wait is stopped, which closes the latest answer.
  arm(id) {
    waits.push({ id, description: `Checks ${id} finish`, status: 'armed', runs: [], done: false })
    window.server.changed()
  },
  fire() {
    const wait = waits.find(entry => entry.status === 'armed')
    if (!wait) return
    wait.status = 'met'
    window.server.changed()
    if (!state.running) setTimeout(() => { if (!state.running && !state.down) window.turn.start(`wait-resume-${wait.id}`) }, 60)
  },
  stop() {
    const wait = waits.find(entry => entry.status === 'armed')
    if (!wait) return
    Object.assign(wait, { status: 'cancelled', done: true, answer: messages.findLast(msg => msg.role === 'assistant').id })
    window.server.changed()
  },
  // Whether this tab follows the running turn's stream.
  attached: () => Boolean(live),
  ask(request) { state.asked.push({ ...request, asking_run_id: state.runId }) },
  // The turn ends in the server's order: the show step of what it asked,
  // then its close, then done. With an answer waiting, the close starts the
  // answer's own turn (`a-answer`) in the same commit, and says so.
  end() {
    const stream = live
    live = null
    const runId = state.runId
    if (state.queued.length) {
      const rows = state.queued
      const [row] = rows
      const { run_ended_ts: endedTs } = close()
      state.queued = []
      messages.push(...rows)
      begin(nextAnswerRun())
      system.send({ type: 'chat_run_started', chatId: CHAT, chat_id: CHAT })
      stream?.enqueue(encode({ assistant_message_id: runId, type: 'queued_turn_starting', ts: row.ts, message: row, messages: rows }))
      stream?.enqueue(encode({ assistant_message_id: runId, type: 'done', run_ended_ts: endedTs }))
      stream?.close()
      return
    }
    if (state.reply) stream?.enqueue(encode({ assistant_message_id: runId, type: 'text_final', content: state.reply, text_item_id: `t-${runId}` }))
    let endedAt = Date.now()
    return replayTurnEnd({
      chatId: CHAT, runId, get endedAt() { return endedAt }, shows: state.asked.length > 0,
      show() {
        state.open = [...state.open, ...state.asked]
        state.version += 1
      },
      finish() { endedAt = close().run_ended_ts },
      projection,
      chat: event => stream?.enqueue(encode({ assistant_message_id: runId, ...event })),
      system: system.send,
      closeStream: () => stream?.close(),
    })
  },
}

if (params.get('waiting') === '1') {
  begin('later-1')
  state.reply = 'Checking the links meanwhile. '
  state.open = []
  state.version += 1
  state.queued = [{ role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '', ts: Date.now(),
    cid: 'answered-before', owner_block_run_id: 'a-ask', owner_answers: [{ key: publish.key, kind: publish.kind, prompt: publish.prompt,
      selected: ['Publish'], chosen: ['0'], asked: { id: publish.id, kind: publish.kind, prompt: publish.prompt, options: publish.options, asking_run_id: 'a-ask' } }] }]
}

window.server = {
  state,
  // The restart's drain: the running turn parks (its reply is final), and
  // the platform goes away.
  restart() {
    if (state.running) close({ cut: true })
    state.down = true
    window.server.onRestart?.()
    try { live?.error(new TypeError('network error')) } catch {}
    live = null
    system.drop()
  },
  readDelay: 0,
  answerDelay: 0,
  // The chat changed: a saved copy of it no longer proves its own rows.
  touch() { chat.updated_at = new Date().toISOString(); state.version += 1 },
  // The server goes on saving a part of a reply already on screen.
  savedText(id, content) {
    messages.find(row => row.id === id).blocks = [{ type: 'text', content }]
    window.server.touch()
  },
  changed: () => system.send({ type: 'chat_wait_changed', chatId: CHAT, chat_id: CHAT, source: 'timer' }),
  // How long a press takes to commit (ms): it is a request of its own.
  pressDelay: 0,
  up(resumeId = null) {
    state.down = false
    if (state.pressed) state.pressed.status = 'activated'
    if (resumeId) begin(resumeId)
  },
}

// The saved rows as the server serves them: a press shows where it was made.
const pressItem = () => ({ key: 'restart', kind: 'restart', prompt: restartRequest.prompt, restart: state.pressed.status,
  asked: { id: restartRequest.id, kind: 'restart', prompt: restartRequest.prompt, options: [], asking_run_id: 'a-ask' } })
const leads = (wait, msg) => (wait.answer ? wait.answer === msg.id
  : wait.runs[0] && messages.find(row => row.role === 'assistant' && runOf(row.id) === wait.runs[0]) === msg)
const served = () => messages.map(msg => {
  const lines = msg.role !== 'assistant' ? [] : waits.filter(wait => leads(wait, msg))
    .map(wait => waitLine(wait, !wait.answer))
  if (lines.length) return { ...msg, wait_summaries: lines }
  if (!state.pressed || msg.cid !== state.pressed.recordedIn) return msg
  const { owner_unanswered: _listed, ...record } = msg
  return { ...record, owner_answers: [...msg.owner_answers, pressItem()] }
})

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const path = parsed.pathname
  const method = (options.method || 'GET').toUpperCase()
  // While the platform is down nothing answers.
  return respond(async () => {
    if (state.down) throw new TypeError('Failed to fetch')
    return serve(path, method, options, parsed.searchParams)
  }, 20 + (path === `/api/chats/${CHAT}` ? window.server.readDelay : path.endsWith('/input-requests/answers') ? window.server.answerDelay : 0))
}

async function serve(path, method, options, query) {
  if (path === `/api/chats/${CHAT}/input-requests/answers` && method === 'POST') {
    window.calls.answers += 1
    const body = JSON.parse(options.body)
    if (withdrawn) {
      for (const item of body.answers) {
        const request = state.open.find(entry => entry.id === item.request_id)
        messages.push({ role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'owner_request_closed', content: '',
          ts: Date.now(), cid: `owner-request-closed:${request.id}`, owner_answers: [], owner_block_run_id: state.site,
          owner_unanswered: [{ id: request.id, kind: request.kind, prompt: request.prompt, options: request.options, asking_run_id: request.asking_run_id }] })
      }
      const ids = new Set(body.answers.map(item => item.request_id))
      state.open = state.open.filter(entry => !ids.has(entry.id))
      state.version += 1
      await new Promise(resolve => { window.server.onRestart = resolve })
      throw new TypeError('Failed to fetch')
    }
    const ids = new Set(body.answers.map(item => item.request_id))
    const answers = body.answers.map(item => {
      const request = state.open.find(entry => entry.id === item.request_id)
      const labels = (item.selected || []).map(id => request.options.find(option => option.id === id)?.label)
      return { key: request.key, kind: request.kind, prompt: request.prompt, ...(labels.length ? { selected: labels, chosen: item.selected } : {}),
        asked: { id: request.id, kind: request.kind, prompt: request.prompt, options: request.options, asking_run_id: request.asking_run_id } }
    })
    const row = { role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '',
      ts: Date.now(), cid: body.cid, owner_answers: answers, owner_block_run_id: body.answer_site_run_id || state.site }
    state.open = state.open.filter(entry => !ids.has(entry.id))
    if (state.open.length) {
      row.owner_unanswered = state.open.map(({ id, kind, prompt, options, asking_run_id }) => ({ id, kind, prompt, options, asking_run_id }))
    }
    state.version += 1
    if (state.running) {
      state.queued = [...state.queued, row]
      system.send({ type: 'chat_owner_input_changed', chatId: CHAT, inputKind: null })
      system.send({ type: 'chat_wait_changed', chatId: CHAT, chat_id: CHAT, source: 'owner_requests' })
      return json({ status: 'queued', answer_turn: 'queued', message: row, requests: state.open,
        block_run_id: state.site, requests_version: state.version }, 202)
    }
    messages.push(row)
    begin(nextAnswerRun())
    if (lose) {
      // Saved, and the turn started; the restart's drain cuts what the commit
      // published, and drops the response.
      await new Promise(resolve => { window.server.onRestart = resolve })
      throw new TypeError('Failed to fetch')
    }
    await replayAnswerCommit({ chatId: CHAT, runId: state.runId, system: system.send, projection })
    return json({ status: 'started', answer_turn: 'new', message: row, requests: state.open,
      block_run_id: state.site, requests_version: state.version }, 202)
  }
  if (path === `/api/chats/${CHAT}/input-requests/r-restart/restart` && method === 'POST') {
    window.calls.restarts += 1
    const body = JSON.parse(options.body)
    if (window.server.pressDelay) await new Promise(resolve => setTimeout(resolve, window.server.pressDelay))
    const latest = messages.findLast(msg => msg.role === 'user')
    const listed = latest?.owner_unanswered?.some(item => item.id === 'r-restart')
    if (!listed) {
      messages.push({ role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'restart_press', content: '',
        ts: Date.now(), cid: 'restart-press:r-restart', owner_answers: [], owner_block_run_id: body.answer_site_run_id || state.site,
        owner_unanswered: [{ id: restartRequest.id, kind: 'restart', prompt: restartRequest.prompt, options: [], asking_run_id: 'a-ask' }] })
    }
    state.pressed = { status: 'restart_requested', recordedIn: listed ? latest.cid : 'restart-press:r-restart' }
    state.open = state.open.filter(entry => entry.id !== 'r-restart')
    state.version += 1
    return json({ status: 'restart_requested', owner_requests: state.open, owner_block_run_id: state.site, owner_requests_version: state.version }, 202)
  }
  // One page of the history, as the server cuts it.
  const page = () => {
    const all = served(), limit = Number(query.get('limit') || 20)
    const start = query.get('after') !== null ? Number(query.get('after')) : Math.max(0, Number(query.get('before') ?? all.length) - limit)
    const end = query.get('before') !== null ? Number(query.get('before')) : start + limit
    return { messages: all.slice(start, end), offset: start, total: all.length }
  }
  const detail = () => ({
    ...chat, ...page(),
    run_id: state.running ? runOf(state.runId) : null, run_status: state.running ? 'running' : null,
    runtime_revision: state.runUpdates,
    active_assistant_message_id: state.running ? state.runId : null, goal: null, handoff: null, pending_messages: state.queued, pending_question_id: null,
    waits: owedWaits(), turn_results: turnResults(), background_helpers: [], owner_requests: state.open, owner_block_run_id: state.site,
    owner_requests_version: state.version,
  })
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json([chat, other])
  if (path === '/api/chats/other' || path === '/api/chats/other/runtime') {
    const messages = [{ role: 'user', id: 'o-u', cid: 'o-c', ts: now - 130000, content: 'Another question.' },
      { role: 'assistant', id: 'o-a', ts: now - 125000, run_ended_ts: now - 120000, blocks: [{ type: 'text', content: 'Another reply.' }] }]
    return json({ ...other, ...(path.endsWith('runtime') ? {} : { messages, offset: 0, total: 2 }), runtime_revision: 3, run_id: null, run_status: null,
      active_assistant_message_id: null, goal: null, handoff: null, pending_messages: [], pending_question_id: null, waits: [], background_helpers: [],
      owner_requests: [], owner_block_run_id: 'o-a', owner_requests_version: 1 })
  }
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) {
    const { messages: _m, offset: _o, total: _t, ...runtime } = detail()
    return json(runtime)
  }
  if (path === `/api/chats/${CHAT}/stream`) return state.running ? runStream() : new Response(null, { status: 204 })
  if (path === `/api/chats/${CHAT}/activity`) return json({ events: mail, next_before: null })
  if (path === '/api/health') return json({ ok: true, boot_id: 'boot-1' })
  return shellRead(path) || json({})
}

localStorage.setItem('token', 'fixture-token')

// `document.visibilityState` as the test sets it (`window.setHidden`), so a
// page hidden and shown again can be driven; a real visibilitychange follows.
let hidden = false
Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => (hidden ? 'hidden' : 'visible') })
Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
window.setHidden = value => {
  hidden = value
  document.dispatchEvent(new Event('visibilitychange'))
}

// The live block now: the requests it draws, the reply it follows, how many
// replies follow it, and whether focus is in it.
window.blockState = () => {
  const row = [...document.querySelectorAll('.owner-requests-row:not(.owner-requests-row--aside)')]
    .find(node => node.checkVisibility({ checkVisibilityCSS: true }) && node.querySelector('[data-request-id]'))
  if (!row) return { live: null }
  const kids = [...row.parentElement.children]
  const at = kids.indexOf(row)
  const prose = node => node?.querySelector('.chat__text')
  const before = kids.slice(0, at).reverse().find(prose)
  return {
    live: [...row.querySelectorAll('[data-request-id]')].map(node => `${node.dataset.requestId}:${node.dataset.state}`).join(','),
    follows: prose(before)?.textContent.slice(0, 40) || null,
    repliesAfter: kids.slice(at + 1).filter(node => node.classList.contains('chat__reply') && !node.classList.contains('chat__reply--foot')).length,
    focused: row.contains(document.activeElement),
    error: row.querySelector('.owner-requests__error')?.textContent || null,
  }
}

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
