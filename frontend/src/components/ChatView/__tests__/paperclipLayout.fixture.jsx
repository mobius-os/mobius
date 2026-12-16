// The real App over an in-page fake backend, with one to three chat panes
// tiled side by side, each chat's last reply asking the owner a question and
// an approval (so each block has two paperclips). Every POST to
// /api/client-error is kept in `window.clientErrors`. `?panes=<1|2|3>` tiles
// that many chats; `?helper=1` gives the first chat a live helper (its docked
// preview). All content is invented.
import * as paneModel from '../../Shell/paneModel.js'
import * as tabModel from '../../Shell/tabModel.js'

const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { 'Content-Type': 'application/json' },
})
const params = new URLSearchParams(location.search)
const paneCount = Math.max(1, Math.min(3, Number(params.get('panes') || 1)))
const withHelper = params.get('helper') === '1'
const withoutRequests = params.get('requests') === '0'
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const CHAT_IDS = ['chat-secret-alpha', 'chat-secret-beta', 'chat-secret-gamma']
const chats = CHAT_IDS.map((id, i) => ({
  id, title: `Private title ${i}`, created_at: iso(3600000 + i), updated_at: iso(60000 + i),
  running: false, has_messages: true, provider: 'claude', model: null,
}))
const para = 'The changelog lists every merged change since the winter release, grouped by area, and the style guide asks for short sentences, plain words and product names in full. '
const messagesOf = chatId => {
  const messages = []
  for (let i = 0; i < 6; i += 1) {
    messages.push({ role: 'user', id: `${chatId}-u${i}`, cid: `${chatId}-c${i}`, ts: now - 3000000 + i * 60000, content: `Draft part ${i + 1}, please.` })
    messages.push({ role: 'assistant', id: `${chatId}-a${i}`, ts: now - 2990000 + i * 60000, run_ended_ts: now - 2980000 + i * 60000, blocks: [{ type: 'text', content: para + para }] })
  }
  messages.push({ role: 'user', id: `${chatId}-u-ask`, cid: `${chatId}-c-ask`, ts: now - 600000, content: 'Please get them ready and published.' })
  messages.push({ role: 'assistant', id: `${chatId}-a-ask`, ts: now - 590000, run_ended_ts: now - 580000, blocks: [
    { type: 'text', content: 'The notes are ready. Two things are yours; they are below.' },
  ] })
  return messages
}
const requestsOf = chatId => [
  { id: `${chatId}-r-publish`, key: 'publish', kind: 'approval', revision: 1, action_key: 'site:notes:publish',
    prompt: 'Publish the confidential release notes?', options: [
      { id: '0', label: 'Publish', description: 'Post them now.' },
      { id: '1', label: 'Not now', description: 'Keep them as a draft.' }] },
  { id: `${chatId}-r-title`, key: 'title', kind: 'question', revision: 1, prompt: 'What should the private announcement be called?', options: [] },
]
const helper = chatId => (withHelper && chatId === CHAT_IDS[0] ? [{
  id: 'helper-1', name: 'review', title: 'Reviewing the notes', status: 'running', provider: 'claude',
  started_at: iso(30000), peer_chat_id: 'helper-chat',
}] : [])
const detail = chatId => {
  const messages = messagesOf(chatId)
  return {
    ...chats.find(chat => chat.id === chatId), messages, offset: 0, total: messages.length,
    run_id: null, run_status: null, runtime_revision: 3, active_assistant_message_id: null,
    goal: null, handoff: null, pending_messages: [], pending_question_id: null,
    waits: [], background_helpers: helper(chatId), owner_requests: withoutRequests ? [] : requestsOf(chatId), owner_requests_version: 1, owner_block_run_id: null, running: false,
  }
}
const runtime = chatId => {
  const { messages: _messages, offset: _offset, total: _total, ...rest } = detail(chatId)
  return rest
}

window.clientErrors = []
const nativeFetch = window.fetch.bind(window)
const encode = event => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`)
window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  if (parsed.pathname === '/api/client-error') {
    window.clientErrors.push(JSON.parse(options.body || '{}'))
    return new Response(null, { status: 204 })
  }
  const path = parsed.pathname
  await new Promise(resolve => setTimeout(resolve, 20))
  if (path === '/api/events/system') {
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(encode({ type: 'system_stream_open', subscriptionId: 'sub-1' }))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  }
  if (path === '/api/chats') return json(chats)
  let match = path.match(/^\/api\/chats\/([^/]+)$/)
  if (match) return CHAT_IDS.includes(match[1]) ? json(detail(match[1])) : json({ detail: 'Not found' }, 404)
  match = path.match(/^\/api\/chats\/([^/]+)\/runtime$/)
  if (match) return json(runtime(match[1]))
  if (/^\/api\/chats\/[^/]+\/stream$/.test(path)) return new Response(null, { status: 204 })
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
// Builder mode, the chats tiled left to right.
if (paneCount > 1 && !localStorage.getItem(paneModel.STORAGE_KEY)) {
  let ws = paneModel.seedFromFlatTabs([tabModel.makeTab('chat', CHAT_IDS[0])])
  ws = paneModel.setViewMode(ws, 'panes')
  for (let i = 1; i < paneCount; i += 1) {
    const last = paneModel.paneIdsInOrder(ws).at(-1)
    ws = paneModel.splitPaneWithTab(ws, tabModel.makeTab('chat', CHAT_IDS[i]), { paneId: last, edge: 'right' })
  }
  localStorage.setItem(paneModel.STORAGE_KEY, paneModel.serializeWorkspace(ws))
}

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
