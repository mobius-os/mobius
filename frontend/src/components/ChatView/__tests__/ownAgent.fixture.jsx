// The owner (@sam) asks her own agent inside a chat @alice shared with her
// (ownAgentMounted.test.js), over in-page fake backends. The page is the real
// App; the shared chat's sandboxed frame, which the harness serves this same
// file, is the real ChatEmbed over @alice's Möbius. Her agent's chat is `mine`:
// it exists from the start with `?made=1`, `window.agentChatsAsked` counts the
// asks for it and `?down=1` refuses them. What is sent there is in
// `window.asked` and starts a turn, which `window.agentSays(event)` streams and
// `window.agentDone(text, { request, error })` ends, leaving `request` open or
// breaking off with `error`. `window.posted(on)` says whether everything said
// reached the shared chat. In the frame, `window.shared(row)` adds a row to it.
// With `?task=1` the agents can work on a task together (sharedTaskFake.js, in
// each of the two pages for itself); `window.sent` lists the whole messages sent
// to her agent. All content is invented.
import '../../ui/Button.css'
import '../../../index.css'
import { encode, eventStream, json, respond, respondStream, shellRead, systemStream } from './ownerFakeServer.js'
import { fakeTask } from './sharedTaskFake.js'

const inFrame = window !== window.top
const params = new URLSearchParams(location.search)
const nativeFetch = window.fetch.bind(window)
const system = systemStream()
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const reply = (id, ts, ...blocks) => ({ role: 'assistant', id, ts, run_ended_ts: ts + 4000, blocks })
const detail = (id, title, messages, extra = {}) => ({
  id, title, created_at: iso(3600000), updated_at: iso(0), activity_at: iso(0), has_messages: messages.length > 0,
  provider: 'claude', model: null, agent_settings_json: { model: 'test-model' }, messages, offset: 0, total: messages.length,
  running: false, run_id: null, run_status: null, runtime_revision: 1, active_assistant_message_id: null, goal: null, handoff: null,
  pending_messages: [], pending_revision: 1, pending_question_id: null, waits: [], background_helpers: [],
  owner_requests: [], owner_block_run_id: null, owner_requests_version: 0, ...extra,
})
const chatReads = (path, chat) => {
  if (path === `/api/chats/${chat.id}`) return json(chat)
  if (path !== `/api/chats/${chat.id}/runtime`) return null
  const { messages: _messages, offset: _offset, total: _total, ...runtime } = chat
  return json(runtime)
}
function serving(serve) {
  window.fetch = async (input, options = {}) => {
    const parsed = new URL(String(input?.url || input), location.href)
    // The frame reaches @alice's Möbius through the relay on @sam's.
    const path = parsed.pathname.replace(/^\/api\/chat-invites\/i-1\/key\//, '/api/')
    if (!path.startsWith('/api/')) return nativeFetch(input, options)
    return respond(() => serve(path, (options.method || 'GET').toUpperCase(), options.body ? JSON.parse(options.body) : {}))
  }
}

const [{ createElement }, { createRoot }] = await Promise.all([import('react'), import('react-dom/client')])
const root = createRoot(document.getElementById('root'))
if (inFrame) {
  const alice = { role: 'owner', handle: '@alice', member: null }
  const trip = detail('trip', 'Weekend in Lisbon', [
    { role: 'user', id: 'u1', cid: 'c1', ts: now - 900000, content: 'Plan a weekend in Lisbon for two, late March.', _author: alice },
    reply('a1', now - 890000, { type: 'text', content: 'Friday evening in Alfama, Saturday in Belém and Sunday in Sintra.\n\nWhich dates suit you both?' }),
  ])
  window.shared = row => {
    trip.messages = [...trip.messages, { role: 'user', cid: `s-${trip.messages.length}`, ts: Date.now(), _author: { role: 'guest', handle: '@sam', member: 'm-1' }, ...row }]
    trip.total = trip.messages.length
    trip.updated_at = new Date().toISOString()
    trip.runtime_revision += 1
    system.send({ type: 'chat_wait_changed', chatId: 'trip', chat_id: 'trip' })
  }
  const taskFor = fakeTask({ me: '@sam', moved: () => window.shared({ _author: alice, content: 'Let’s see.' }) })
  serving((path, _method, body) => {
    const [taskPath, op] = path.match(/^\/api\/chats\/trip\/shared-task(?:\/(\w+))?$/) || []
    if (taskPath) return window.noTasks ? json({ detail: 'Not Found' }, 404) : taskFor(op || 'look', body)
    if (path === '/api/app-chat-embeds/session') {
      return json({
        chat_id: 'trip', instance_id: window.instanceId, token: 'guest-session-token', role: 'guest', handle: '@sam', owner_handle: '@alice',
        operations: ['chat:read', 'chat:stream', 'chat:send', 'chat:stop', 'chat:uploads', 'chat:media'],
        expires_at: new Date(Date.now() + 3600000).toISOString(),
        theme: { css: ':root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a; --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-fg: #fff; }', bg: '#000', mode: 'dark' },
      })
    }
    if (path === '/api/events/system') return system.open()
    if (path.endsWith('/stream')) return new Response(null, { status: 204 })
    return chatReads(path, trip) || shellRead(path) || json({})
  })
  // Added before the page's own listener, so with `window.silent` that one never
  // hears of a switch: a frame that hands over nothing when it should.
  window.addEventListener('message', event => {
    if (event.data?.instanceId) window.instanceId = event.data.instanceId
    if (window.silent && event.data?.type === 'moebius:chat-embed:own-agent') event.stopImmediatePropagation()
  })
  const [{ QueryClientProvider }, { queryClient }, { beginEphemeralAuth }, { default: ChatEmbed }] = await Promise.all([
    import('@tanstack/react-query'), import('../../../queryClient.js'), import('../../../api/client.js'), import('../../ChatEmbed/ChatEmbed.jsx'),
  ])
  beginEphemeralAuth()
  root.render(createElement(QueryClientProvider, { client: queryClient }, createElement(ChatEmbed)))
} else {
  const theme = document.createElement('style')
  theme.textContent = `:root { color-scheme: dark; --bg: #000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a;
    --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-fg: #fff; --accent-dim: rgba(139, 108, 247, .14);
    --green: #4ade80; --green-text: #86efac; --danger: #f87171; --danger-text: #fca5a5; }
    body { background: var(--bg); color: var(--text); }`
  document.head.append(theme)
  const notes = detail('notes', 'Meeting notes', [
    { role: 'user', id: 'n-u', cid: 'n-c', ts: now - 500000, content: 'About meeting notes.' },
    reply('n-a', now - 490000, { type: 'text', content: 'Here is a short first pass.' }),
  ])
  const mine = detail('mine', 'Your agent: Weekend in Lisbon', [])
  const invite = {
    id: 'i-1', chat_id: 'trip', from_handle: '@alice', chat_title: 'Weekend in Lisbon', activity_at: iso(200000),
    agent_chat_id: params.has('made') ? 'mine' : null, agent_unposted: false, agent_broke_off: false,
  }
  window.agentChatsAsked = 0
  window.asked = []
  window.sent = []
  const taskFor = params.has('task') && fakeTask({ me: '@sam' })
  // What the running turn has said: a view that connects again reads it all.
  let said = []
  let stream = null
  const changed = type => {
    mine.runtime_revision += 1
    system.send({ type, chatId: 'mine', chat_id: 'mine', run_id: mine.run_id })
  }
  window.agentSays = event => {
    said.push(event)
    stream?.enqueue(encode(event))
  }
  // As a server ends a turn: its words, its error or open question and the end
  // come over the stream, which by then has reached the page.
  window.agentDone = async (content, { request = null, error = null, stopped = false } = {}) => {
    while (!stream) await new Promise(resolve => setTimeout(resolve, 20))
    window.agentSays({ type: 'text', content, text_item_id: 't-1' })
    const steps = { type: 'tool', tool: 'Bash', tool_use_id: 't1', input: 'Check your calendar for March', output: 'ok', status: 'done' }
    const broke = error ? [{ type: 'error', message: error }] : []
    broke.forEach(window.agentSays)
    const row = reply(mine.active_assistant_message_id, Date.now() - 4000, steps, { type: 'text', content }, ...broke)
    mine.messages = [...mine.messages, row]
    mine.updated_at = new Date().toISOString()
    Object.assign(mine, { total: mine.messages.length, running: false, run_status: null, active_assistant_message_id: null })
    if (request) Object.assign(mine, { owner_requests: [request], owner_block_run_id: row.id, owner_requests_version: mine.owner_requests_version + 1 })
    if (request) {
      window.agentSays({
        type: 'owner_requests_changed', requests: mine.owner_requests, hidden: false,
        block_run_id: mine.owner_block_run_id, requests_version: mine.owner_requests_version,
      })
    }
    window.agentSays({ type: 'done', run_ended_ts: Date.now() })
    stream?.close()
    stream = null
    said = []
    changed('chat_run_finished')
    mine.run_id = null
    invite.agent_broke_off = !!error || stopped
    system.send({ type: 'chat_invites_changed' })
  }
  window.posted = on => {
    invite.agent_unposted = !on
    system.send({ type: 'chat_invites_changed' })
  }
  serving((path, method, body) => {
    if (path === '/api/events/system') return system.open()
    if (path === '/api/chats') return json([notes])
    if (path === '/api/chat-invites') return json({ invitations: [], shared_with_me: [{ ...invite }] })
    if (path === '/api/chat-invites/i-1/relay') return json({ root: '/api/chat-invites/i-1/key' })
    if (path === '/api/chat-invites/i-1/open') {
      return json({ capability: 'g'.repeat(40), chat_id: 'trip', root: '/api/chat-invites/i-1/key', from_handle: '@alice', chat_title: 'Weekend in Lisbon' })
    }
    if (path === '/api/chat-invites/i-1/shared-task') {
      const { op, ...rest } = body
      if (rest.yes) invite.agent_chat_id = 'mine'
      return taskFor ? taskFor(op, rest) : json({ can: false, task: null })
    }
    if (path === '/api/chat-invites/i-1/agent-chat') {
      window.agentChatsAsked += 1
      if (params.has('down')) return json({ detail: 'Off' }, 500)
      invite.agent_chat_id = 'mine'
      return json({ chat_id: 'mine' })
    }
    if (path === '/api/chats/mine/messages') {
      window.asked.push(body.content)
      window.sent.push(body)
      const message = { role: 'user', id: `m-${window.asked.length}`, cid: body.cid, ts: Date.now(), content: body.content }
      const run = `run-${window.asked.length}`
      mine.messages = [...mine.messages, message]
      invite.agent_broke_off = false
      Object.assign(mine, { total: mine.messages.length, running: true, run_id: run, run_status: 'running', active_assistant_message_id: run })
      changed('chat_run_started')
      return json({ status: 'started', run_id: run, message, assistant_message_id: run }, 202)
    }
    if (path === '/api/chat/stop') {
      return window.agentDone('You have nothing on', { stopped: true }).then(() => json({ stopped: true }))
    }
    if (path === '/api/chats/mine/stream' && mine.running) {
      return respondStream(() => eventStream(controller => {
        stream = controller
        const send = event => controller.enqueue(encode(event))
        send({ type: 'stream_snapshot', items: [], assistant_message_id: mine.active_assistant_message_id })
        said.forEach(send)
        send({ type: 'catch_up_done' })
      }))
    }
    if (path.endsWith('/stream')) return new Response(null, { status: 204 })
    return chatReads(path, notes) || chatReads(path, mine) || shellRead(path) || json({})
  })
  localStorage.setItem('token', 'fixture-token')
  const { default: App } = await import('../../../App.jsx')
  root.render(createElement(App))
}
