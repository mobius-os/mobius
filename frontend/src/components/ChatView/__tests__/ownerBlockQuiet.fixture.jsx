// The real App over an in-page fake backend, opened at rest on a chat whose
// last reply asked the owner a question (its owner_input call is in that
// reply). Turns the owner did not start then run by themselves, driven by the
// page through `window.turn`: `start(id)` (a helper's result or a wait: a run
// with no message of the owner's, announced on the system stream as the
// server does), `text`, `ask` (the run adds a second request), `revise` (it
// rewords the open one), `withdraw` (it withdraws it) and `end` (its reply is
// saved, then done), `stopped()` (after the owner's Stop: the run's close,
// which the dying runner writes some time after the stop answered).
// `?away=1` gives the other chat a transcript, so the drawer lists it.
// `?running=1` opens the chat with such a turn already
// writing (a reload mid-turn), `?ended=<n>` after n of them. `window.blockFrames` records, every frame, the
// live block (which DOM node, its top, what it draws).
// Turn ends and answers publish in the server's recorded order
// (ownerFakeServer.js). All content is invented.
import { json, encode, eventStream, respond, shellRead, systemStream, replayTurnEnd, replayAnswerCommit } from './ownerFakeServer.js'
import { publishChanges, publishContext, publishLinks, publishList } from './publishFixtureData.js'

const params = new URLSearchParams(location.search)
const CHAT = 'quiet'
const mixed = params.get('mixed') === '1'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chats = [{
  id: CHAT, title: 'Release notes', created_at: iso(3600000), updated_at: iso(60000),
  running: false, has_messages: true, provider: 'claude', model: null,
}, {
  id: 'other', title: 'Other chat', created_at: iso(3500000), updated_at: iso(120000),
  running: false, has_messages: params.get('away') === '1', provider: 'claude', model: null,
}]
const para = 'The changelog lists every merged change since the winter release, grouped by area, and the style guide asks for short sentences, plain words and product names in full. '
const tone = { asking_run_id: 'a-ask', id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal should the release notes read?', options: [
  { id: '0', label: 'Plain and friendly', description: 'Short sentences, no jargon.' },
  { id: '1', label: 'Formal', description: 'Full sentences, product names in full.' }] }
const publish = { asking_run_id: 'a-ask', id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
  prompt: 'Publish the release notes to the public site?', context: 'Publishing emails the subscriber list.', options: [
    { id: '0', label: 'Publish', description: 'Post them now and email subscribers.' },
    { id: '1', label: 'Later', description: 'Keep them as a draft.' }] }
const ownerInput = (id, input, result) => ({
  type: 'tool', tool: 'mcp__mobius_control__owner_input', tool_use_id: id, status: 'done',
  input: JSON.stringify(input), output: JSON.stringify({ result, key: input.key }),
})
const messages = []
for (let i = 0; i < 6; i += 1) {
  messages.push({ role: 'user', id: `u${i}`, cid: `c${i}`, ts: now - 3000000 + i * 60000, content: `Draft part ${i + 1} of the release notes, please.` })
  messages.push({ role: 'assistant', id: `a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
}
messages.push({ role: 'user', id: 'u-ask', cid: 'c-ask', ts: now - 600000, content: 'Get the notes ready; ask me what you need.' })
messages.push({ role: 'assistant', id: 'a-ask', ts: now - 590000, run_ended_ts: now - 580000, blocks: [
  { type: 'text', content: 'The notes are drafted. A helper is checking the links; one thing is yours, below.' },
  // Two contiguous activity blocks compact to one summary; no owner_input
  // tool row survives the actual compact=1 detail projection.
  { type: 'activity', activity_id: '13:1:3', message_index: 13, start: 1, end: 3,
    entries: [{ idx: 1, item: { type: 'thinking' } },
      { idx: 2, item: { type: 'tool', tool: 'mcp__mobius_control__owner_input', status: 'done', tool_use_id: 'ask-tone' } }],
    tool_count: 1 },
] })
// `?readable=1`: every entry shape at once (choices with descriptions, an
// approval with context, several answers, a typed answer), for captures.
const channels = { asking_run_id: 'a-ask', id: 'r-channels', key: 'channels', kind: 'question', revision: 1, multiple: true,
  prompt: 'Where should the notes appear?', options: [
    { id: '0', label: 'Blog', description: 'The full notes, with screenshots.' },
    { id: '1', label: 'Newsletter' },
    { id: '2', label: 'In-app banner', description: 'One line linking to the blog.' }] }
const note = { asking_run_id: 'a-ask', id: 'r-note', key: 'note', kind: 'question', revision: 1,
  prompt: 'Anything the notes must mention?', context: 'For example a thank-you or a known issue.' }
// `?secret=1`: a block holding one secure input and nothing to submit.
const secret = { asking_run_id: 'a-ask', id: 'r-secret', key: 'mail', kind: 'secret', revision: 1, prompt: 'Mail key',
  state: { status: 'pending' },
  secure_input: { title: 'Mail key', description: 'Goes to the mail connector.', fields: [{ name: 'api_key', label: 'API key', type: 'password' }] } }
// `?approvals=<n>`: n approvals of one kind, as a review run asks them, with a
// question among them and one approval whose options are its own.
const approvals = Array.from({ length: Number(params.get('approvals') || 0) }, (_, i) => ({
  asking_run_id: 'a-ask', id: `r-pr-${i}`, key: `pr-${i}`, kind: 'approval', revision: 1, action_key: `pr-status:${i}`,
  prompt: `${['Squash and merge', 'Open for review:', 'Push the proposed repair to'][i % 3]} acme/notes#${120 + i}`,
  // One with a long context of its own, the rest a title; each with its size.
  context: i === 3 ? `Moves the changelog into one file per area.\n${'Each entry keeps its date, its author and its guide. '.repeat(8)}`
    : 'Group the changelog by area and link every entry to its guide',
  changes: { files: 1 + i, added: 1040 + i, removed: 15 + i },
  links: [{ label: `acme/notes#${120 + i}`, url: `https://github.com/acme/notes/pull/${120 + i}` }],
  options: [{ id: '0', label: 'Approve this exact action' }, { id: '1', label: 'Not now' }] }))
// An approval that posts a note: what it sends is never cut short.
const ask = { asking_run_id: 'a-ask', id: 'r-ask', key: 'ask', kind: 'approval', revision: 1, action_key: 'pr-status:ask', whole: true,
  prompt: 'Ask for approval: acme/notes#140', links: [{ label: 'acme/notes#140', url: 'https://github.com/acme/notes/pull/140' }],
  context: 'Group the changelog by area and link every entry to its guide, its author and its date\nAsking: alice, bob\nNote, exactly as posted: @alice @bob please approve this exact version.',
  options: [{ id: '0', label: 'Approve this exact action' }, { id: '1', label: 'Not now' }] }
const close = { asking_run_id: 'a-ask', id: 'r-close', key: 'close', kind: 'approval', revision: 1, action_key: 'github:acme/notes:pr:99:close',
  prompt: 'Close the duplicate pull request?', links: [{ label: 'acme/notes#99', url: 'https://github.com/acme/notes/pull/99' }],
  options: [{ id: '0', label: 'Close #99 (Recommended)', description: 'With a comment linking its replacement.' }, { id: '1', label: 'Not now' }] }
// `?elsewhere=1`: approvals open in three chats, as the Notifications panel
// lists them: the one waiting longest first, `asked` telling which that is.
// `&only=<chat>` keeps one of them; `window.refuse` names a chat whose next answers are refused.
const asked = ['r-e1', 'r-e3', 'r-e2', 'r-close']
const pull = (id, repo, number, prompt, about, changes) => ({ asking_run_id: `run-${id}`, id, key: id, kind: 'approval', revision: 1, action_key: `pr-status:${id}`,
  prompt: `${prompt} ${repo}#${number}`, context: about, changes, links: [{ label: `${repo}#${number}`, url: `https://github.com/${repo}/pull/${number}` }],
  options: [{ id: '0', label: 'Approve this exact action' }, { id: '1', label: 'Not now' }] })
let elsewhere = params.get('elsewhere') === '1' ? [
  { chat_id: 'spring', title: 'Spring release notes', requests: [
    pull('r-e1', 'acme/notes', 120, 'Squash and merge', 'Group the changelog by area and link every entry to its guide', { files: 4, added: 212, removed: 38 }),
    pull('r-e2', 'acme/notes', 121, 'Open for review:', 'Add the winter screenshots', { files: 1, added: 6, removed: 0 })] },
  { chat_id: 'garden', title: 'Garden planner: watering reminders that follow the weather', requests: [
    pull('r-e3', 'acme/garden', 31, 'Push the proposed repair to', 'Skip a reminder after rain', { files: 12, added: 1480, removed: 902 })] },
  { chat_id: 'site', title: 'Site clean-up', requests: [close] },
].filter(chat => !params.get('only') || chat.chat_id === params.get('only')) : []
const elsewhereSent = window.elsewhereSent = []
// `?publish=<n>`: a publish card for n changed files.
const { list: publishFiles, ...publishCounts } = publishChanges(publishList(Number(params.get('publish') || 0)))
const sendCard = { asking_run_id: 'a-ask', id: 'r-send', key: 'send', kind: 'approval', revision: 1, action_key: 'pr-status:send', whole: true,
  prompt: 'Open a draft pull request on acme/notes', context: publishContext, links: publishLinks, changes: publishCounts,
  options: [{ id: '0', label: 'Approve this exact action' }, { id: '1', label: 'Not now' }] }
// `?pullset=1`: one set card listing made-up pull requests of the owner's own
// (`&repos=2` across two repositories), its record's view and Stop
// (`window.pullSetReads`, `window.pullSetStops`); `&pullsetRead=fails` or
// `refused` answers the read with an error; `&pullsetEnd=done` has every
// ticked one merged by the time the record reads it, and `=queued` has the
// first in GitHub's merge queue.
const twoRepos = params.get('repos') === '2'
const pullSet = { asking_run_id: 'a-ask', id: 'r-set', key: 'pull-set-notes', kind: 'approval', revision: 1, action_key: 'pull-set:notes',
  prompt: 'Get these pull requests merged?',
  context: 'Untick any you want to leave out.\nThis allows the agent to: ask for reviews; push reviewed fixes; merge each one once its review and checks pass.\nEnds when all are merged or closed, or after 7 days.',
  options: [{ id: '0', label: 'Approve these pull requests' }, { id: '1', label: 'Not now' }],
  pull_set: { rows: [
    { id: 'p1', title: 'Group the changelog by area', repo: 'acme/notes', number: 3128, changes: { files: 16, added: 229, removed: 499 } },
    { id: 'p2', title: 'Link every entry to its guide', repo: twoRepos ? 'acme/guides' : 'acme/notes', number: 3131, changes: { files: 2, added: 14, removed: 3 } },
    { id: 'p3', title: 'Add the winter screenshots', repo: 'acme/notes', number: null, changes: { files: 4, added: 40, removed: 0 }, prepared: true },
  ] } }
let pullSetView = null
window.pullSetReads = 0
window.pullSetStops = 0
const pullSetRows = ticked => pullSet.pull_set.rows.map(row => ({ ...row, ticked: ticked.includes(row.id),
  state: !row.number ? 'not_open' : params.get('pullsetEnd') === 'done' && ticked.includes(row.id) ? 'merged' : params.get('pullsetEnd') === 'queued' && row.id === 'p1' ? 'queued' : 'open' }))
let open = params.get('pullset') === '1' ? [...approvals, pullSet]
  : approvals.length ? [approvals[0], tone, ...approvals.slice(1), ...(params.get('ask') === '1' ? [ask] : []), close]
  : publishFiles.length ? [sendCard]
  : params.get('secret') === '1' ? [secret]
  : params.get('onlyPublish') === '1' ? [publish]
  : params.get('readable') === '1' ? [tone, publish, channels, note]
    : mixed ? [{ ...tone, asking_run_id: 'a5' }, publish] : [tone]
let pendingOpen = null
let blockRunId = 'a-ask'
let requestsVersion = params.get('onlyPublish') === '1' ? 2 : 1
let running = false
let runId = null
let reply = ''
let tools = []
let turns = 0
let startedAt = 0
let queued = []
// Stop answered: the runner is gone from memory, but its run row stays
// open until the runner's own teardown closes it (`window.turn.stopped()`),
// as the server's Stop leaves it for a runner that was still working.
let stopping = false
window.stopCalls = 0
// `window.holdFinalStopRead = true` holds back the response of the last of
// Stop's confirmation reads (they start over about five seconds; the last
// one starts after four) until `window.releaseFinalStopRead()`, as a slow
// network does: the response says what the runtime read when it was made.
let stoppedAt = 0
const FINAL_STOP_READ_AFTER_MS = 4000

const nativeFetch = window.fetch.bind(window)
const system = systemStream()
const announce = system.send
let live = null
const send = event => live?.enqueue(encode({ assistant_message_id: runId, ...event }))
const items = () => [...(reply ? [{ type: 'text', content: reply, text_item_id: `t-${runId}` }] : []),
  ...tools.map(tool => ({ ...tool, input: JSON.parse(tool.input) }))]
const runStream = () => eventStream(controller => {
  live = controller
  controller.enqueue(encode({ type: 'stream_snapshot', items: items(), assistant_message_id: runId }))
  controller.enqueue(encode({ type: 'catch_up_done', ts: Date.now() }))
})

// `?goal=1`: the chat carries an active Goal, as a Goal chat does through its turns.
const goal = { id: 'goal-notes', revision: 1, objective: 'Publish the release notes', status: 'active',
  resumable: false, handoff: { kind: 'automatic', reason: 'helpers' }, plan: null }

// While a stopped run's row is still open, a read returns its reply as saved
// so far, as the server persists it.
const shownMessages = () => (stopping
  ? [...messages, { role: 'assistant', id: runId, ts: startedAt, blocks: reply ? [{ type: 'text', content: reply }] : [] }]
  : messages)
const detail = () => ({
  ...chats[0], running, messages: params.get('detached') === '1' ? messages.slice(0, 10) : shownMessages(),
  offset: 0, total: shownMessages().length,
  run_id: running ? runId : null, run_status: running ? 'running' : null,
  runtime_revision: 10 + turns * 2 + (running ? 0 : 1),
  active_assistant_message_id: running ? runId : null, goal: params.get('goal') === '1' ? goal : null, handoff: null, pending_messages: queued, pending_revision: queued.length, pending_question_id: null,
  auto_resume_on_limit: params.get('parked') === 'limit',
  waits: [], background_helpers: [], owner_requests: open, owner_block_run_id: blockRunId,
  owner_requests_version: requestsVersion,
})
// The runtime read's `running` is the runner in memory; `run_status` is the
// run row's (the chat detail's `running` counts the open row too).
const runtime = () => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail()
  return { ...rest, running: running && !stopping }
}
// `?owner=1`: the drawer row carries the owner signal, as the server derives
// it: an open request shown and not muted, while no turn runs.
const ownerSignal = params.get('owner') === '1'
const ownerKind = () => (ownerSignal && !running && open.some(entry => !entry.muted) ? 'question' : null)
const announceOwner = () => ownerSignal && announce({ type: 'chat_owner_input_changed', chatId: CHAT, inputKind: open.some(entry => !entry.muted) ? 'question' : null })
const changed = () => send({ type: 'owner_requests_changed', requests: open, hidden: false,
  block_run_id: blockRunId, requests_version: requestsVersion })
const tool = (input, result) => {
  const block = ownerInput(`oi-${runId}-${tools.length}`, input, result)
  tools.push(block)
  send({ type: 'tool_start', tool: block.tool, tool_use_id: block.tool_use_id, input })
  send({ type: 'tool_output', tool_use_id: block.tool_use_id, content: block.output })
  send({ type: 'tool_end', tool_use_id: block.tool_use_id })
}

window.turn = {
  prepend() {
    messages.unshift({ role: 'user', id: 'u-older', cid: 'older', ts: now - 4000000, content: 'Earlier draft.' },
      { role: 'assistant', id: 'a-older', ts: now - 3990000, run_ended_ts: now - 3980000,
        blocks: [{ type: 'text', content: 'Earlier answer.' }] })
    announce({ type: 'chat_updated', chatId: CHAT, chat_id: CHAT })
  },
  // A run nobody typed for starts: a helper's result, say. With `ownerText`,
  // the owner typed it in another tab or on another device: its saved row is
  // in the next read, but this tab never sent it.
  start(id = `helper-activity-${turns + 1}`, ownerText = null) {
    startedAt = Date.now()
    if (ownerText) messages.push({ role: 'user', id: `u-${id}`, cid: `c-${id}`, ts: startedAt - 1, content: ownerText })
    runId = id
    reply = ''
    tools = []
    running = true
    turns += 1
    chats[0].running = true
    chats[0].updated_at = new Date().toISOString()
    announce({ type: 'chat_run_started', chatId: CHAT, chat_id: CHAT, run_id: id })
  },
  text(content) {
    reply += content
    send({ type: 'text', content, text_item_id: `t-${runId}` })
  },
  ask() {
    pendingOpen = [...(pendingOpen || open).filter(entry => entry.id !== publish.id),
      { ...publish, asking_run_id: runId }]
    tool({ op: 'add', key: 'publish', kind: 'approval', prompt: publish.prompt, options: publish.options }, 'created')
  },
  revise() {
    const current = (pendingOpen || open).find(entry => entry.id === tone.id) || tone
    const { muted: _muted, ...unmuted } = current
    const revised = { ...unmuted, revision: current.revision + 1, prompt: 'How formal should the release notes and the announcement read?' }
    pendingOpen = (pendingOpen || open).map(entry => (entry.id === tone.id ? revised : entry))
    tool({ op: 'update', key: 'tone', prompt: revised.prompt }, 'revised')
  },
  withdraw() {
    open = open.filter(entry => entry.id !== tone.id)
    requestsVersion += 1
    messages.push({ role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'owner_request_closed',
      cid: 'owner-request-closed:r-tone', ts: Date.now(), content: '', owner_answers: [],
      owner_unanswered: [{ id: tone.id, kind: tone.kind, prompt: tone.prompt, options: tone.options, asking_run_id: tone.asking_run_id }],
      owner_block_run_id: blockRunId })
    tool({ op: 'withdraw', key: 'tone', reason: 'The helper found the house style.' }, 'withdrawn')
    changed()
  },
  // The stopped run's close: its partial reply saved, the block site moved
  // to it (a bump), then the run's end on the system stream. `saved` is the
  // reply the close persists, when it differs from what the stream showed.
  stopped(saved = reply) {
    messages.push({ role: 'assistant', id: runId, ts: Math.max(Date.now() - 1000, startedAt), run_ended_ts: Date.now(),
      blocks: saved ? [{ type: 'text', content: saved }] : [] })
    blockRunId = runId
    requestsVersion += 1
    running = false
    stopping = false
    chats[0].running = false
    chats[0].updated_at = new Date().toISOString()
    announce({ type: 'chat_run_finished', chatId: CHAT, chat_id: CHAT, run_id: runId })
  },
  // The run ends, in the server's order: the show step publishes what is
  // new, then the run's close saves its reply and moves the block site to
  // it, then done; the stream's last text comes first.
  end() {
    const endedAt = Date.now()
    const ended = runId
    const savedReply = { role: 'assistant', id: ended, ts: Math.max(endedAt - 1000, startedAt), run_ended_ts: endedAt, blocks: [
      ...(reply ? [{ type: 'text', content: reply }] : []), ...tools] }
    const stream = live
    live = null
    const emit = event => stream?.enqueue(encode({ assistant_message_id: ended, ...event }))
    if (reply) emit({ type: 'text_final', content: reply, text_item_id: `t-${ended}` })
    return replayTurnEnd({
      chatId: CHAT, runId: ended, endedAt, shows: !!pendingOpen,
      show() {
        open = pendingOpen
        pendingOpen = null
        requestsVersion += 1
      },
      finish() {
        messages.push(savedReply)
        blockRunId = ended
        requestsVersion += 1
        running = false
        chats[0].running = false
        chats[0].updated_at = new Date().toISOString()
      },
      projection: () => ({ requests: open, hidden: false, block_run_id: blockRunId, requests_version: requestsVersion }),
      chat: emit,
      system: event => (event.type === 'chat_owner_input_changed' && !ownerSignal ? null : announce(event)),
      closeStream: () => stream?.close(),
    })
  },
}
// `?ended=<n>`: n such turns already ran (a reload, or another tab, after them).
for (let i = 0; i < Number(params.get('ended') || 0); i += 1) {
  turns += 1
  messages.push({ role: 'assistant', id: `helper-activity-${turns}`, ts: now - 300000 + i * 1000, run_ended_ts: now - 299000 + i * 1000,
    blocks: [{ type: 'text', content: `Helper ${turns} reported: every link resolves.` }] })
  blockRunId = `helper-activity-${turns}`
}
// `?parked=1`: a later run parked on a limit after saving part of its reply.
// A parked reply never grows (a resume is a new run), so the park moved the
// server's block site to it. `?parked=limit`: its provider-limit card is
// drawn too, and the chat continues by itself hours later, so a message sent
// meanwhile waits in the queue. Any other name (`?parked=storage`) is a pause
// of that kind that began with a message already queued.
// `&manual=1`: the server left that pause to the owner's Resume.
if (params.get('parked')) {
  const parked = params.get('parked')
  const pause = parked === '1' ? null
    : parked === 'limit' ? { message: 'Usage limit reached.', kind: 'usage_limit', provider: 'claude', wait: 3 * 3600000 }
      : { message: 'This turn is paused.', kind: parked, wait: 60000 }
  if (parked === 'limit') chats[0].agent_settings_json = { model: 'test-model' }
  if (pause && parked !== 'limit') queued = [{ role: 'user', content: 'Also check the links.', cid: 'c-queued', ts: now - 198000 }]
  messages.push({ role: 'user', id: 'u-parked', cid: 'c-parked', ts: now - 200000, content: 'Check the screenshots too.' },
    { role: 'assistant', id: 'run-parked', ts: now - 199000, blocks: [{ type: 'text', content: 'Parked partway through the screenshots.' },
      ...(pause ? [{ type: 'error', message: pause.message, resumable: true,
        pause: { kind: pause.kind, ...(pause.provider && { provider: pause.provider }), check_at: new Date(now + pause.wait).toISOString(),
          ...(params.get('manual') && { manual: true }) } }] : [])] })
  blockRunId = 'run-parked'
}
// `?failedStart=1`: the owner's next message started a run that failed before
// it saved any reply; its close is the block site all the same.
if (params.get('failedStart') === '1') {
  messages.push({ role: 'user', id: 'u-failed', cid: 'c-failed', ts: now - 200000, content: 'Also add the migration notes.' })
  blockRunId = 'run-failed'
}
if (params.get('persist') === '1') {
  const saved = JSON.parse(localStorage.getItem('quiet-fixture-state') || 'null')
  if (saved) {
    messages.splice(0, messages.length, ...saved.messages)
    open = saved.open
    requestsVersion = saved.requestsVersion
    blockRunId = saved.blockRunId
    turns = saved.turns
  }
}
if (params.get('running') === '1') {
  window.turn.start()
  if (params.get('revised') === '1') window.turn.revise()
  reply = 'Checking the helper’s link report against the notes. ' + para
}

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  // Every response takes a little time, as it does over a real network.
  return respond(() => serve(parsed.pathname, options))
}

window.asked = new Set() // every path the app has asked for
async function serve(path, options) {
  window.asked.add(path)
  if (path === '/api/chats/input-requests/approvals') {
    // Slower than the panel opens, unless it was read before.
    if (elsewhere.length) await new Promise(resolve => setTimeout(resolve, 400))
    window.approvalsRead = true
    return json(elsewhere)
  }
  const answered = elsewhere.find(chat => path === `/api/chats/${chat.chat_id}/input-requests/answers`)
  if (answered) {
    const body = JSON.parse(options.body)
    elsewhereSent.push({ chat: answered.chat_id, ...body })
    const ids = body.answers.map(item => item.request_id)
    if (window.refuse === answered.chat_id) {
      window.refuse = null
      return json({ detail: { code: 'request_changed', message: 'Changed.', request_ids: ids } }, 409)
    }
    const requests = answered.requests.filter(request => !ids.includes(request.id))
    elsewhere = elsewhere.map(chat => (chat === answered ? { ...chat, requests } : chat)).filter(chat => chat.requests.length)
      .sort((a, b) => asked.indexOf(a.requests[0].id) - asked.indexOf(b.requests[0].id))
    return json({ status: 'started', requests, requests_version: 2 }, 202)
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
        asked: { id: request.id, kind: request.kind, prompt: request.prompt, context: request.context, changes: request.changes, whole: request.whole, links: request.links, options: request.options, multiple: request.multiple, asking_run_id: request.asking_run_id, pull_set: request.pull_set },
        ...(item.rows ? { rows: item.rows, set_card: request.id } : {}),
      }
    })
    const set = body.answers.find(item => item.request_id === pullSet.id && item.rows)
    if (set) {
      const done = params.get('pullsetEnd') === 'done'
      pullSetView = { id: pullSet.id, live: !done, ended: done ? 'done' : null,
        ended_text: done ? 'This set card ended: every pull request it covers is merged or closed.' : null,
        rows: pullSetRows(set.rows) }
    }
    const row = { role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '',
      ts: Date.now(), cid: body.cid, owner_answers: answers,
      owner_block_run_id: body.answer_site_run_id || blockRunId }
    messages.push(row)
    open = open.filter(entry => !ids.has(entry.id))
    requestsVersion += 1
    runId = `a-answer-${turns + 1}`
    reply = ''
    tools = []
    running = true
    turns += 1
    chats[0].running = true
    if (params.get('persist') === '1') localStorage.setItem('quiet-fixture-state', JSON.stringify({ messages, open, requestsVersion, blockRunId, turns }))
    await replayAnswerCommit({ chatId: CHAT, runId, projection: () => ({ requests: open }),
      system: event => (event.type === 'chat_owner_input_changed' && !ownerSignal ? null : announce(event)) })
    return json({ status: 'started', answer_turn: 'new', message: row, requests: open,
      block_run_id: blockRunId, requests_version: requestsVersion }, 202)
  }
  if (path === `/api/chats/${CHAT}/input-requests/mute` && (options.method || '').toUpperCase() === 'POST') {
    // Mute changes only whether the shown revisions need the owner.
    const body = JSON.parse(options.body)
    window.muteCalls = [...(window.muteCalls || []), body]
    if (window.muteFails) return json({ detail: 'Möbius could not save that.' }, 503)
    const shown = new Map(body.requests.map(item => [item.request_id, item.revision]))
    open = open.map(entry => (shown.get(entry.id) !== entry.revision ? entry
      : body.muted ? { ...entry, muted: true } : (({ muted: _muted, ...rest }) => rest)(entry)))
    requestsVersion += 1
    announceOwner()
    return json({ requests: open, block_run_id: blockRunId, requests_version: requestsVersion })
  }
  if (path === `/api/chats/${CHAT}/messages` && params.get('parked') === 'limit') {
    const body = JSON.parse(options.body)
    const row = { role: 'user', content: body.content, cid: body.cid, ts: Date.now() }
    window.queuedMessages = queued = [...queued, row]
    return json({ status: 'queued', running, pending_message: row, position: queued.length, ts: row.ts }, 202)
  }
  if (path === '/api/chat/stop' && (options.method || '').toUpperCase() === 'POST') {
    // The runner stops; Stop ends its stream and announces the run's end
    // at once (the server's _finalize_broadcast_if_running), though the run
    // row closes later.
    window.stopCalls += 1
    if (running) {
      stopping = true
      stoppedAt = Date.now()
      live?.enqueue(encode({ assistant_message_id: runId, type: 'done', cost_usd: 0 }))
      live?.close()
      live = null
      announce({ type: 'chat_run_finished', chatId: CHAT, chat_id: CHAT, run_id: runId })
    }
    return json({ stopped: true })
  }
  if (path === `/api/github/pulls/set-approval/${pullSet.id}`) {
    window.pullSetReads += 1
    if (params.get('pullsetRead') === 'fails') return json({ detail: 'Unavailable' }, 503)
    if (params.get('pullsetRead') === 'refused') return json({ detail: 'Only the owner' }, 403)
    return pullSetView ? json(pullSetView) : json({ detail: 'Not found' }, 404)
  }
  if (path === `/api/github/pulls/set-approval/${pullSet.id}/stop` && (options.method || '').toUpperCase() === 'POST') {
    window.pullSetStops += 1
    if (pullSetView?.live) {
      pullSetView = { ...pullSetView, live: false, ended: 'stopped', ended_text: 'The owner pressed Stop on this set card.' }
    }
    return json(pullSetView)
  }
  if (path === '/api/events/system') return system.open()
  if (path === '/api/chats') return json(chats.map(chat => ({ ...chat, ...(ownerSignal && chat.id === CHAT ? { owner_input_kind: ownerKind() } : {}) })))
  if (path === '/api/chats/other') return json({ ...chats[1], runtime_revision: 3, run_id: null, run_status: null, offset: 0, total: params.get('away') === '1' ? 2 : 0,
    messages: params.get('away') === '1' ? [{ role: 'user', id: 'o-u', cid: 'o-c', ts: now - 130000, content: 'Another question.' },
      { role: 'assistant', id: 'o-a', ts: now - 125000, run_ended_ts: now - 120000, blocks: [{ type: 'text', content: para }] }] : [],
    pending_messages: [], owner_requests: [], owner_requests_version: 0, running: false })
  if (path === '/api/chats/other/runtime') return json({ ...chats[1], runtime_revision: 3, run_id: null, run_status: null, pending_messages: [],
    owner_requests: [], owner_requests_version: 0, running: false })
  if (path === `/api/chats/${CHAT}`) return json(detail())
  if (path === `/api/chats/${CHAT}/runtime`) {
    const answer = json(runtime())
    if (window.holdFinalStopRead && stopping && Date.now() - stoppedAt > FINAL_STOP_READ_AFTER_MS) {
      window.holdFinalStopRead = false
      window.finalStopReadHeld = true
      await new Promise(release => { window.releaseFinalStopRead = release })
    }
    return answer
  }
  if (path === `/api/chats/${CHAT}/stream`) return running && !stopping ? runStream() : new Response(null, { status: 204 })
  return shellRead(path) || json({})
}

localStorage.setItem('token', 'fixture-token')

// Every frame from `start()` until `stop()`: the live block (a number naming
// its DOM node, so a remount reads as a new number), its top in the scroller,
// the requests it draws and the row it follows.
const nodeIds = new WeakMap()
let nextNode = 1
window.blockFrames = {
  frames: [],
  start() {
    this.frames = []
    this.running = true
    const tick = () => {
      if (!this.running) return
      const row = document.querySelector('.owner-requests-row:not(.owner-requests-row--aside)')
      const entries = row ? [...row.querySelectorAll('[data-request-id]')] : []
      if (row && !nodeIds.has(row)) nodeIds.set(row, nextNode++)
      const scroller = document.querySelector('.chat__scroll:has(.chat__list > li)')
      const view = scroller?.getBoundingClientRect()
      // The reply it follows: the nearest one before it with prose.
      let before = row?.previousElementSibling
      while (before && !before.querySelector('.chat__text')) before = before.previousElementSibling
      const record = document.querySelector('.owner-requests-record')
      let recordAfter = record?.previousElementSibling
      while (recordAfter && !recordAfter.dataset.key) recordAfter = recordAfter.previousElementSibling
      this.frames.push({
        t: Math.round(performance.now()),
        node: row ? nodeIds.get(row) : null,
        live: entries.length > 0,
        ids: entries.map(entry => entry.dataset.requestId).join(','),
        prompts: [...(row?.querySelectorAll('.qcard__text') || [])].map(node => node.textContent.slice(0, 40)).join('|'),
        top: row && view ? Math.round(row.getBoundingClientRect().top - view.top) : null,
        follows: before?.querySelector('.chat__text')?.textContent.slice(0, 24) ?? null,
        scrollTop: scroller ? Math.round(scroller.scrollTop) : null,
        scrollHeight: scroller?.scrollHeight ?? null,
        mode: scroller?.dataset.scrollMode ?? null,
        tail: [...(scroller?.querySelectorAll('.chat__list > *') || [])].slice(-5).map(node => `${node.className.split(' ').at(-1)}:${Math.round(node.getBoundingClientRect().height)}`).join(' '),
        focused: !!row?.contains(document.activeElement),
        typed: row?.querySelector('textarea')?.value ?? null,
        record: record && view ? `${recordAfter?.dataset.key}+${record.previousElementSibling?.className.split(' ').at(-1)}#${[...record.parentNode.children].indexOf(record)}@${Math.round(record.getBoundingClientRect().top - view.top)}` : null,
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
