// Shared chats over an in-page fake backend (sharedChatsMounted.test.js).
// `?as=owner` (the default) is the real App: chats in Chats, Shared, Pinned and
// Archived, one shared chat where the owner (@sam) and a guest (@alice) have
// both written, and its sharing sheet starting as `?sheet=empty|people|link|
// ended|refused`; the sheet's changes are kept like the server keeps them, and
// `window.shareCalls` lists them. `?many=1` adds a long Chats list, and
// `?received=1` an invitation and a chat shared with @sam. `?as=guest` is that chat as @alice sees it in
// her chat-only session (the tree ChatEmbed renders once its grant is
// exchanged); `?card=approval|key` ends it on a card only the owner may answer,
// `?asks=open` leaves three questions open, for @alice, for @sam and for anyone
// (`window.answersSent` lists what is submitted, and `window.askInstead(id,
// person)` has the agent give one to someone else; `&goal=1` adds a Goal that
// waits on @alice's), `?asks=answered` has @alice's and @sam's answers instead,
// `?agent=1` has @alice's own agent answer her after @sam's last message, and
// `window.agentSays(text, kind)` has it write again, `?paused=1` has the chat's own
// agent's last reply paused, to be resumed once, before @alice asks hers,
// `?alone=1` loads only @alice's rows and `?new=1` none yet. `?work=1` gives its second reply a
// note and steps on the way, which @alice is sent as bare markers, `?task=1`
// has agents that can work on a task together (sharedTaskFake.js; `window.sent`
// lists the messages sent), and
// `?live=1` has a reply still being written, whose stream
// `window.chatEvent(event)` publishes on. `?page=public` is the public
// read-only page for that chat; `window.publicChanged()` sends the page's
// `changed` event and `window.publicReads` counts its reads. `?page=join` is
// @alice opening her join link in a tab that kept another chat's pass, with no
// answer to the first try, and
// `window.joinKeys` lists the keys sent. `window.systemEvent(event)` publishes
// on the shell's stream. All content is invented.
import '../../ui/Button.css'
import '../../../index.css'
import { encode, eventStream, json, respond, respondStream, shellRead, systemStream } from './ownerFakeServer.js'
import { fakeTask } from './sharedTaskFake.js'

// A dark theme as the server serves one, and the shell's fonts, which this
// page does not link itself.
const themeStyle = document.createElement('style')
themeStyle.textContent = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
  --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-fg: #fff; --accent-dim: rgba(139, 108, 247, .14);
  --green: #4ade80; --green-text: #86efac; --danger: #f87171; --danger-text: #fca5a5; }
  body { background: var(--bg); color: var(--text); }`
document.head.append(themeStyle)
const fonts = document.createElement('link')
fonts.rel = 'stylesheet'
fonts.href = '/vendor/fonts/mobius-fonts.css'
document.head.append(fonts)

const params = new URLSearchParams(location.search)
const as = params.get('as') || 'owner'
const page = params.get('page') || ''
const sheetStart = params.get('sheet') || 'empty'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chat = (id, title, offset, extra = {}) => ({
  id, title, created_at: iso(offset + 3600000), updated_at: iso(offset), activity_at: iso(offset),
  running: false, has_messages: true, provider: 'claude', model: null, agent_settings_json: { model: 'test-model' }, ...extra,
})
const chats = [
  chat('trip', 'Weekend in Lisbon', 60000, { shared: true, shared_with: ['@alice', '@bob'] }),
  chat('notes', 'Meeting notes', 120000),
  chat('budget', 'Household budget', 180000, { shared: true, shared_with: [] }),
  chat('garden', 'Garden plan', 240000, { shared: true, shared_with: ['@alice'], pinned_at: iso(900000) }),
  chat('reading', 'Reading list', 300000),
  chat('old', 'Old tax questions', 400000, { shared: true, shared_with: ['@dana'], archived_at: iso(100000) }),
]
if (params.has('many')) {
  for (let i = 1; i <= 60; i += 1) chats.push(chat(`many-${i}`, `Everyday chat ${i}`, i * 7200000))
}
const received = params.has('received')
  ? {
      invitations: [{ id: 'i-1', from_handle: '@dana', chat_title: 'Kitchen plans' }],
      shared_with_me: [{ id: 'i-2', chat_id: 'far', from_handle: '@alice', chat_title: 'Book club', activity_at: iso(200000) }],
    }
  : { invitations: [], shared_with_me: [] }
const owner = { role: 'owner', handle: '@sam', member: null }
const alice = { role: 'guest', handle: '@alice', member: 'm-alice' }
const reply = (id, ts, content) => ({ role: 'assistant', id, ts, run_ended_ts: ts + 5000, blocks: [{ type: 'text', content }] })
const transcripts = {
  trip: [
    { role: 'user', id: 'u1', cid: 'c1', ts: now - 900000, content: 'Plan a weekend in Lisbon for two, late March.' },
    reply('a1', now - 890000, 'Friday evening in Alfama, Saturday in Belém with the tower and the monastery, and Sunday for the Gulbenkian and a long lunch.'),
    { role: 'user', id: 'u2', cid: 'c2', ts: now - 600000, content: 'Can we add a day trip to Sintra?', _author: alice },
    reply('a2', now - 590000, 'Yes: take the train from Rossio on Saturday morning, see Pena Palace first, and come back for dinner. Belém moves to Sunday morning.'),
    { role: 'user', id: 'u3', cid: 'c3', ts: now - 300000, content: 'Good. Keep the whole trip under 600 euros.', _author: owner },
    reply('a3', now - 290000, 'Done. Two nights in a guesthouse near Graça, trains and tickets come to about 540 euros.'),
  ],
}
// The agent's steps as the server sends them (backend reply_view.py): whole to
// the owner, one marker for a run of them to anyone else.
const step = (id, tool, input, output) => ({ type: 'tool', tool, tool_use_id: id, input, output, status: 'done' })
if (params.has('work')) {
  const steps = as === 'guest' ? [[{ type: 'work' }], [{ type: 'work' }]] : [
    [{ type: 'thinking', content: 'Sam is off on Monday, so Sunday can run late.', duration_ms: 4000 },
      step('t1', 'Read', '/data/shared/calendar.md', 'Sam: off on Monday')],
    [step('t2', 'Bash', 'trains lisbon sintra --saturday', '08:10, 08:40'), step('t3', 'WebSearch', 'Pena Palace opening hours', '')],
  ]
  const row = transcripts.trip.find(entry => entry.id === 'a2')
  row.run_ended_ts = row.ts + 130000
  row.blocks = [...steps[0], { type: 'text', content: 'I’ll look up the trains first.' }, ...steps[1], ...row.blocks]
}
const live = params.has('live')
if (live) {
  transcripts.trip.push({ role: 'user', id: 'u4', cid: 'c4', ts: now - 9000, content: 'Which train back on Sunday?', _author: alice })
}
// What a guest's own agent says, posted from her Möbius (backend chat_writer
// AppendGuestAgentMessage): a row of its own kind under her stamp.
const agentRow = (id, ts, content) => ({ role: 'user', kind: 'guest_agent', cid: id, ts, content, _author: alice })
if (params.has('agent')) {
  transcripts.trip.push(agentRow('agent-1', now - 250000, 'I checked Alice’s calendar:\n\n- she is free **27–29 March**\n- her train pass covers the *Sintra* line\n\nNothing is booked yet.'))
}
let paused = params.has('paused')
if (paused) {
  transcripts.trip.at(-1).blocks.push({ type: 'error', message: 'This turn was interrupted before it finished. Tap Resume to continue.', resumable: true, pause: { kind: 'interrupted' } })
  transcripts.trip.push(
    { ...agentRow('ask-1', now - 200000, 'Which weekend am I free?'), kind: 'guest_ask' },
    agentRow('agent-2', now - 190000, 'You’re free 27–29 March.'),
  )
}
let chatStream = null
window.chatEvent = event => chatStream.enqueue(encode(event))
// A card only the owner may answer, open at the end of the chat.
const card = params.get('card')
if (card) {
  const question = card === 'key'
    ? { header: 'Key', question: 'Allow a new key, trains, for api.trains.example?', options: [{ id: 'allow', label: 'Allow' }, { id: 'deny', label: 'Not now' }] }
    : { question: 'Send “Trip dates” to dana@example.com?', options: [{ label: 'Allow' }, { label: 'Deny' }], owner_only: true }
  transcripts.trip.push({ role: 'user', id: 'u4', cid: 'c4', ts: now - 200000, content: 'Tell Dana the dates.', _author: alice }, {
    role: 'assistant', id: 'a4', ts: now - 190000, blocks: [{ type: 'text', content: 'This needs an answer first.' }, {
      type: 'question', question_id: 'card-1', questions: [question],
      ...(card === 'key' ? { key_request: { id: 'k-1', key: 'trains', reason: 'Look up train times', sites: [{ host: 'api.trains.example', methods: ['GET'], paths: ['/*'] }] } } : {}),
    }],
  })
}
// Questions as the server serves them to everyone in the chat.
const asks = params.get('asks')
const ask = (id, person, prompt, labels = []) => ({
  id, key: id, kind: 'question', revision: 1, asking_run_id: 'a3', prompt, for: person,
  options: labels.map((label, index) => ({ id: String(index), label })),
})
const QUESTIONS = [
  ask('diet', { role: 'guest', handle: '@alice' }, 'Is there anything you don’t eat?', ['No fish', 'No meat', 'I eat everything']),
  ask('card', { role: 'owner', handle: '@sam' }, 'Which card should the booking go on?'),
  ask('train', { role: 'anyone' }, 'Which train on Friday?', ['17:10', '18:40']),
]
if (asks === 'answered') {
  const answered = (index, asked, answer) => ({
    role: 'user', id: `answers-${index}`, cid: `answers-${index}`, ts: now - 200000 + index, hidden: true, kind: 'continuation',
    continuation_reason: 'question_answer', content: '', owner_block_run_id: 'a3',
    owner_answers: [{ key: asked.key, kind: 'question', prompt: asked.prompt, asked, ...answer }],
  })
  transcripts.trip.push(
    answered(1, QUESTIONS[0], { selected: ['No fish'], chosen: ['0'], author: '@alice', by: 'participant' }),
    answered(2, QUESTIONS[2], { selected: ['18:40'], chosen: ['1'] }),
  )
}
window.answersSent = []
let asksVersion = 1
window.askInstead = (id, person) => {
  Object.assign(QUESTIONS.find(entry => entry.id === id), { for: person, revision: 2 })
  asksVersion += 1
  window.systemEvent({ type: 'chat_wait_changed', chatId: 'trip', chat_id: 'trip', source: 'owner_requests' })
}
const goal = params.has('goal') ? {
  id: 'g1', revision: 1, objective: 'Book the weekend', status: 'paused', resumable: true,
  handoff: { kind: 'owner_input', reason: 'saved_card', waiting_for: [{ role: 'guest', handle: '@alice' }] },
} : null
if (params.has('alone')) transcripts.trip = transcripts.trip.slice(2, 4)
const unwritten = params.has('new')
if (unwritten) {
  transcripts.trip = []
  chats.find(entry => entry.id === 'trip').has_messages = false
}
for (const entry of chats) {
  transcripts[entry.id] ||= [
    { role: 'user', id: `${entry.id}-u`, cid: `${entry.id}-c`, ts: now - 500000, content: `About ${entry.title.toLowerCase()}.` },
    reply(`${entry.id}-a`, now - 490000, 'Here is a short first pass.'),
  ]
}
const detail = id => ({
  ...chats.find(entry => entry.id === id), messages: transcripts[id], offset: 0, total: transcripts[id].length,
  run_id: null, run_status: null, recovery_run_id: id === 'trip' && paused ? 'a3' : null, runtime_revision: 3, active_assistant_message_id: null, goal: id === 'trip' ? goal : null, handoff: null,
  ...(live && id === 'trip' ? { running: true, run_id: 'a4', run_status: 'running', active_assistant_message_id: 'a4' } : {}),
  // A shared chat's queue holds the owner's next message and a guest's.
  pending_messages: id === 'trip' && !card && !live && !unwritten && !asks && !params.has('paused') && !params.has('sending') && !params.has('task') ? [
    { role: 'user', cid: 'q-owner', ts: now - 2000, content: 'Then book the guesthouse.', _author: owner },
    { role: 'user', cid: 'q-alice', ts: now - 1000, content: 'And find a fado bar for Friday.', _author: alice },
  ] : [],
  pending_revision: 1, pending_question_id: id === 'trip' && card ? 'card-1' : null, waits: [], background_helpers: [],
  ...(id === 'trip' && asks
    ? { owner_requests: asks === 'open' ? QUESTIONS : [], owner_block_run_id: 'a3', owner_requests_version: asksVersion }
    : { owner_requests: [], owner_block_run_id: null, owner_requests_version: 0 }),
})
const runtime = id => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail(id)
  return rest
}

// The sharing sheet as routes/chat_shares answers it.
const PEOPLE = [
  { id: 'm-alice', handle: '@alice', kind: 'handle', state: 'joined' },
  { id: 'm-bob', handle: '@bob', kind: 'link', state: 'invited' },
]
const ENDED = { id: 'm-alice', handle: '@alice', kind: 'link', state: 'ended' }
const share = {
  refusal: sheetStart === 'refused' ? 'This chat belongs to a project. Share it with the project instead.' : null,
  people: sheetStart === 'ended' ? [ENDED]
    : sheetStart === 'people' || sheetStart === 'link' ? PEOPLE.map(person => ({ ...person })) : [],
  link: sheetStart === 'link' ? { on: true, url: 'https://mobius.example/view-chat#pub-token-1' } : { on: false, url: null },
}
let linkTurns = 1
const sheet = () => ({ chat_id: 'trip', ...share, listed_as_shared: share.people.length > 0 || share.link.on })
window.shareCalls = []
window.invitesDown = params.has('invites-down')

function serveShares(path, method, body) {
  if (path === '/api/chat-shares/trip' && method === 'GET') return json(sheet())
  if (path === '/api/chat-shares/trip/people' && method === 'POST') {
    window.shareCalls.push({ add: body.handle })
    if (share.people.some(person => person.handle === body.handle)) return json({ detail: `${body.handle} is already in this chat.` }, 409)
    const id = `m-${body.handle.slice(1)}`
    share.people.push({ id, handle: body.handle, kind: 'handle', state: 'invited' })
    // @carol's Möbius cannot take it: the owner gets a one-use join link.
    const failed = body.handle === '@carol'
    return json({ ...sheet(), invited: id, delivery: failed ? 'failed' : 'delivered', ...(failed ? { join_url: 'https://mobius.example/join-chat#join-secret-1' } : {}) })
  }
  let match = path.match(/^\/api\/chat-shares\/trip\/people\/([^/]+)\/join-link$/)
  if (match && method === 'POST') return json({ join_url: `https://mobius.example/join-chat#join-${match[1]}` })
  match = path.match(/^\/api\/chat-shares\/trip\/people\/([^/]+)$/)
  if (match && method === 'DELETE') {
    window.shareCalls.push({ remove: match[1] })
    share.people = share.people.filter(person => person.id !== match[1])
    return json(sheet())
  }
  if (path === '/api/chat-shares/trip/link' && method === 'PUT') {
    window.shareCalls.push({ link: body.on })
    share.link = body.on
      ? { on: true, url: `https://mobius.example/view-chat#pub-token-${(linkTurns += 1)}` }
      : { on: false, url: null }
    return json(sheet())
  }
  return null
}

// The public projection (chat_public_view): only allow-listed fields.
window.publicReads = 0
let publicExtra = []
const PICTURE = '/api/public-chats/pub-token-1/media/route.png'
function servePublic(path) {
  if (path !== '/api/public-chats/pub-token-1') return null
  window.publicReads += 1
  const messages = transcripts.trip.map(row => ({
    cid: row.cid || row.id, role: row.role, ts: row.ts,
    author: row.kind === 'guest_agent' ? { handle: null, role: 'guest_agent', label: `${row._author.handle}’s agent` }
      : row.role === 'user' ? { handle: (row._author || owner).handle, role: (row._author || owner).role } : null,
    text: row.role === 'user' ? row.content : row.blocks.map(block => block.content).join('\n\n'),
  }))
  messages.findLast(row => row.role === 'assistant').text += `\n\n![The route through the old town](${PICTURE})\n\nThe green line is the walk.`
  return json({ title: 'Weekend in Lisbon', running: false, messages: [...messages, ...publicExtra] })
}
class FakeEventSource {
  static CLOSED = 2
  constructor(url) {
    this.url = url
    this.readyState = 1
    FakeEventSource.last = this
  }
  close() { this.readyState = 2 }
}
window.EventSource = FakeEventSource
window.publicChanged = () => {
  publicExtra = [{ cid: 'c9', role: 'user', ts: Date.now(), author: { handle: '@alice', role: 'guest' }, text: 'Booked the train tickets.' }]
  FakeEventSource.last?.onmessage?.({ data: JSON.stringify({ type: 'changed' }) })
}

const nativeFetch = window.fetch.bind(window)
const system = systemStream()
window.systemEvent = event => system.send(event)
window.agentSays = (content, kind = 'guest_agent') => {
  transcripts.trip.push({ ...agentRow(`agent-${transcripts.trip.length}`, Date.now(), content), kind })
  chats.find(entry => entry.id === 'trip').updated_at = new Date().toISOString()
  system.send({ type: 'chat_wait_changed', chatId: 'trip', chat_id: 'trip' })
}
window.newInvitation = () => {
  received.invitations.push({ id: 'i-3', from_handle: '@erin', chat_title: 'Band practice' })
  system.send({ type: 'chat_invites_changed' })
}
window.joinKeys = []
function serveJoin(path, body) {
  if (path !== '/api/chat-guests/join') return null
  window.joinKeys.push(body.key)
  if (window.joinKeys.length === 1) throw new TypeError('network error')
  return json({ pass: 'guest-pass', chat_id: 'trip', handle: '@alice' })
}
// Each opening of the joined chat is asked with a pass and answers a fresh one.
window.passesSent = []
function serveGrant(path, headers) {
  if (path !== '/api/chat-guests/embed-capability') return null
  window.passesSent.push(new Headers(headers).get('Authorization'))
  return json({ capability: 'grant', pass: `pass-${window.passesSent.length}`, chat_id: 'trip', handle: '@alice' })
}
// What the frame of a shared chat says once it can take its grant.
window.frameReady = () => {
  const frame = document.querySelector('.chat-guest__frame iframe, .received-chat__frame iframe')
  window.dispatchEvent(new MessageEvent('message', {
    data: { type: 'moebius:chat-embed:bootstrap-ready' }, origin: location.origin, source: frame.contentWindow,
  }))
}
window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  if (page === 'public' && options.headers && JSON.stringify(options.headers).includes('Bearer')) {
    window.publicSentCredential = true
  }
  const grant = serveGrant(parsed.pathname, options.headers)
  if (grant) return grant
  return respond(() => serve(parsed.pathname, (options.method || 'GET').toUpperCase(), options.body ? JSON.parse(options.body) : {}))
}

const taskFor = params.has('task') && fakeTask({
  me: as === 'guest' ? '@alice' : '@sam',
  // As when a message arrives in the chat.
  moved: () => window.agentSays('One more thing from my side.'),
})
window.sent = []
function serveTask(path, body) {
  if (!taskFor) return null
  const [, op] = path.match(/^\/api\/chats\/trip\/shared-task(?:\/(\w+))?$/) || []
  if (path.startsWith('/api/chats/trip/shared-task')) return taskFor(op || 'look', body)
  if (path !== '/api/chats/trip/messages') return null
  window.sent.push(body)
  if (window.refuseTask) return json({ detail: { code: 'shared_task_refused', message: window.refuseTask } }, 409)
  const message = { role: 'user', id: `s-${window.sent.length}`, cid: body.cid, ts: Date.now(), content: body.content, _author: owner }
  transcripts.trip.push(message)
  return json({ status: 'duplicate', running: false, messages: [message] }, 202)
}

async function serve(path, method, body) {
  if (path === '/api/events/system') return system.open()
  const task = serveTask(path, body)
  if (task) return task
  // The chat's own Möbius has not answered the message yet.
  if (params.has('sending') && path === '/api/chats/trip/messages') return new Promise(() => {})
  if (paused && path === '/api/chats/trip/messages' && body.resume_run_id === 'a3') {
    paused = false
    const marker = { role: 'user', kind: 'continuation', continuation_reason: 'manual', id: 'r4', cid: body.cid, ts: Date.now(), content: 'Resume' }
    transcripts.trip.push(marker, reply('a4', Date.now() + 1, 'Booked: two nights near Graça.'))
    return json({ status: 'started', run_id: 'a4', message: marker, assistant_message_id: 'a4' }, 202)
  }
  if (path === '/api/chats') return json(chats)
  if (path === '/api/chat-invites') return window.invitesDown ? json({ detail: 'Off' }, 500) : json(received)
  if (path === '/api/chat-invites/i-2' && method === 'DELETE') {
    received.shared_with_me = []
    return new Response(null, { status: 204 })
  }
  if (path === '/api/chat-invites/i-2/open' && window.hostDown) return json({ detail: "Couldn't reach @alice's Möbius. Try again soon." }, 502)
  if (path === '/api/chat-invites/i-2/open') return json({ detail: 'Your access to this chat has ended. Ask @alice to invite you again.' }, 410)
  // @alice publishes a picture; everyone else shows their initial.
  if (/\/(people|handles)\/alice\/picture$/.test(path)) {
    const canvas = Object.assign(document.createElement('canvas'), { width: 64, height: 64 })
    const paint = canvas.getContext('2d')
    paint.fillStyle = '#c86b4a'
    paint.fillRect(0, 0, 64, 64)
    paint.fillStyle = '#f3d9b8'
    paint.arc(32, 28, 13, 0, 7)
    paint.ellipse(32, 62, 24, 18, 0, 0, 7)
    paint.fill()
    return new Response(await new Promise(done => canvas.toBlob(done)), { headers: { 'content-type': 'image/png' } })
  }
  if (path.endsWith('/picture')) return json({ detail: 'No picture.' }, 404)
  let match = path.match(/^\/api\/chats\/([^/]+)$/)
  if (match) return transcripts[match[1]] ? json(detail(match[1])) : json({ detail: 'Not found' }, 404)
  match = path.match(/^\/api\/chats\/([^/]+)\/runtime$/)
  if (match && transcripts[match[1]]) return json(runtime(match[1]))
  if (live && path === '/api/chats/trip/stream') {
    return respondStream(() => eventStream(controller => {
      chatStream = controller
      window.chatEvent({ type: 'stream_snapshot', items: [], assistant_message_id: 'a4' })
      window.chatEvent({ type: 'catch_up_done' })
    }))
  }
  if (path === '/api/chats/trip/input-requests/answers') {
    window.answersSent.push(body.answers)
    return json({ detail: { code: 'request_changed', message: 'Changed.', request_ids: [] } }, 409)
  }
  if (/\/(activity|goal-plan|message-sources)$/.test(path) && as === 'guest') {
    window.refusedReads = [...(window.refusedReads || []), path]
    return json({ detail: 'Not available to guests.' }, 403)
  }
  if (/^\/api\/chats\/[^/]+\/stream$/.test(path)) return new Response(null, { status: 204 })
  return serveShares(path, method, body) || servePublic(path) || serveJoin(path, body) || shellRead(path) || json({})
}

const [{ createElement }, { createRoot }] = await Promise.all([import('react'), import('react-dom/client')])
const root = createRoot(document.getElementById('root'))
if (page === 'public') {
  history.replaceState(null, '', `${location.pathname}${location.search}#pub-token-1`)
  const { default: PublicChatPage } = await import('../../ChatShare/PublicChatPage.jsx')
  root.render(createElement(PublicChatPage))
} else if (page === 'join') {
  history.replaceState(null, '', `${location.pathname}${location.search}#join-secret-1`)
  sessionStorage.setItem('mobius:chat-guest-pass', JSON.stringify({ pass: 'older-pass', chatId: 'garden', handle: '@alice' }))
  const { default: ChatGuestPage } = await import('../../ChatShare/ChatGuestPage.jsx')
  root.render(createElement(ChatGuestPage))
} else if (as === 'guest') {
  // What ChatEmbed draws once @alice's grant is exchanged: her chat-only
  // session, no owner token, sending allowed, no settings or usage.
  const [{ QueryClient, QueryClientProvider }, client, { default: ChatView }, { default: SharedChatTop }] = await Promise.all([
    import('@tanstack/react-query'), import('../../../api/client.js'), import('../ChatView.jsx'), import('../../ChatShare/SharedTask.jsx'),
    import('../../ChatEmbed/ChatEmbed.css'),
  ])
  client.beginEphemeralAuth()
  client.setEphemeralAuthSession('guest-session-token', 'chat-guest:1:1')
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  document.getElementById('splash')?.remove()
  root.render(createElement(QueryClientProvider, { client: queryClient },
    createElement('div', { className: 'chat-embed' }, createElement(ChatView, {
      chatId: 'trip', embedded: true, showPicker: false, viewer: { role: 'guest', handle: '@alice', ownerHandle: '@sam' },
      embedOperations: ['chat:read', 'chat:stream', 'chat:send', 'chat:stop', 'chat:uploads', 'chat:media'],
      onSystemEvent: () => {},
      composerTop: state => createElement(SharedChatTop, { chatId: 'trip', state }),
    }))))
} else {
  localStorage.setItem('token', 'fixture-token')
  const { default: App } = await import('../../../App.jsx')
  root.render(createElement(App))
}
