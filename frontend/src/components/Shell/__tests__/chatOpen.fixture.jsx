// The real App over an in-page fake backend. Records every /api request so a
// test can pin which reads opening a chat costs. `?skew=<ms>` runs the clock
// ahead, so everything the previous visit persisted is past its staleTime.
// `?live=<id>,<id>` marks chats running: each stream attachment stays open and
// paints a snapshot naming its ordinal, and window.chatOpen.streams counts them.
// `?app-installed` lists one app, id 7. `?long` makes every reply scroll.
// `?pictures` puts two pictures in the last reply. `?asks` leaves one question
// open in the target chat. `?in-projects` adds two projects, garden and kitchen,
// each with two chats of its own; the first of each is pinned.
const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { 'Content-Type': 'application/json' },
})
const skewMs = Number(new URLSearchParams(location.search).get('skew') || 0)
if (skewMs) {
  const nativeNow = Date.now.bind(Date)
  Date.now = () => nativeNow() + skewMs
}

const live = new Set((new URLSearchParams(location.search).get('live') || '').split(',').filter(Boolean))
const delayedStop = new URLSearchParams(location.search).has('delayedStop')
const withApp = new URLSearchParams(location.search).has('app-installed')
const longReplies = new URLSearchParams(location.search).has('long')
const pictures = new URLSearchParams(location.search).has('pictures')
const asks = new URLSearchParams(location.search).has('asks')
const inProjects = new URLSearchParams(location.search).has('in-projects')
const lateStreamId = new URLSearchParams(location.search).has('lateStreamId')
let releaseStream
const streamRelease = lateStreamId ? new Promise(resolve => { releaseStream = resolve }) : null
let confirmStop
const stopConfirmation = delayedStop ? new Promise(resolve => { confirmStop = resolve }) : null
const now = Date.now()
const iso = offset => new Date(now - offset).toISOString()
const chatRow = (id, offset) => ({
  id, title: `Chat ${id}`, created_at: iso(offset + 1000), updated_at: iso(offset),
  running: live.has(id), has_messages: true, provider: 'claude', model: null,
})
const PROJECTS = inProjects ? ['garden', 'kitchen'] : []
const projectChats = PROJECTS.flatMap(id => [
  { ...chatRow(`${id}-a`, 500), project: { id, name: id }, pinned_at: iso(400) },
  { ...chatRow(`${id}-b`, 600), project: { id, name: id } },
])
const chats = [chatRow('target', 1000), chatRow('previous', 2000), chatRow('other', 3000), ...projectChats]
const chatsOf = id => projectChats.filter(chat => chat.project.id === id)
const projects = PROJECTS.map(id => ({
  id, name: id, color: null, project_type: 'blank', template: { kind: 'blank', name: 'Project' },
  created_at: iso(5000), updated_at: iso(600), chats: chatsOf(id),
}))
const message = (chatId, i) => i % 2
  ? { role: 'assistant', id: `${chatId}-a${i}`, ts: now / 1000 - 100 + i, blocks: [{ type: 'text', content: longReplies ? Array.from({ length: 30 }, (_, p) => `Reply ${i}, paragraph ${p}`).join('\n\n') : pictures && i === 5 ? '![One](/icons/icon-192.png)\n\n![Two](/icons/icon-512.png)' : `Reply ${i}` }] }
  : { role: 'user', id: `${chatId}-u${i}`, ts: now / 1000 - 100 + i, content: `Question ${i}` }
const detail = chatId => {
  const messages = Array.from({ length: 6 }, (_, i) => message(chatId, i))
  return {
    ...chats.find(chat => chat.id === chatId), running: live.has(chatId),
    messages, offset: 0, total: messages.length,
    run_id: live.has(chatId) ? `run-${chatId}` : null, run_status: live.has(chatId) ? 'running' : null,
    runtime_revision: 3, active_assistant_message_id: null,
    goal: null, handoff: null, pending_messages: [], pending_question_id: null,
    waits: [], background_helpers: [],
    ...(asks && chatId === 'target' && {
      owner_requests: [{ id: 'ask-1', kind: 'question', revision: 1, prompt: 'Which color?', options: [{ id: '0', label: 'Blue' }, { id: '1', label: 'Green' }] }],
      owner_requests_version: 1, owner_requests_hidden: false, owner_block_run_id: null,
    }),
  }
}
const runtimeOf = chatId => {
  const { messages: _messages, offset: _offset, total: _total, ...runtime } = detail(chatId)
  return runtime
}

let unreachable = false
const requests = []
const nativeFetch = window.fetch.bind(window)
let systemOpened = false
const streams = Object.fromEntries([...live].map(id => [id, { requests: 0, open: 0 }]))
const encode = event => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`)

window.fetch = async (input, options = {}) => {
  const parsed = new URL(String(input?.url || input), location.href)
  if (!parsed.pathname.startsWith('/api/')) return nativeFetch(input, options)
  const method = (options.method || input?.method || 'GET').toUpperCase()
  const path = parsed.pathname
  requests.push(`${method === 'GET' ? '' : `${method} `}${path}${parsed.search}`)
  if (path === '/api/chat/stop' && stopConfirmation) {
    await stopConfirmation
    live.delete('target')
    return json({ stopped: true })
  }
  if (unreachable && path.startsWith('/api/chats/')) throw new TypeError('Failed to fetch')
  // A stream attachment counts when it is requested, before the network delay.
  const liveStream = streams[path.match(/^\/api\/chats\/([^/]+)\/stream$/)?.[1]]
  const attachment = liveStream && ++liveStream.requests
  // Every response takes a little time, as it does over a real network.
  await new Promise(resolve => setTimeout(resolve, 20))
  if (path === '/api/events/system') {
    return new Response(new ReadableStream({ start(controller) {
      systemOpened = true
      controller.enqueue(encode({ type: 'system_stream_open', subscriptionId: 'sub-1' }))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  }
  if (path === '/api/chats') return json(chats)
  if (path === '/api/chats/search') return json(chats.filter(chat => chat.title.includes(parsed.searchParams.get('q'))))
  let match = path.match(/^\/api\/chats\/([^/]+)$/)
  if (match) return chats.some(chat => chat.id === match[1]) ? json(detail(match[1])) : json({ detail: 'Not found' }, 404)
  match = path.match(/^\/api\/chats\/([^/]+)\/runtime$/)
  if (match) return json(runtimeOf(match[1]))
  if (liveStream) {
    const chatId = path.split('/')[3]
    if (chatId === 'target' && streamRelease) await streamRelease
    const signal = options.signal || input?.signal
    if (signal?.aborted) throw new DOMException('Aborted', 'AbortError')
    return new Response(new ReadableStream({ start(controller) {
      liveStream.open++
      signal?.addEventListener('abort', () => {
        liveStream.open--
        controller.error(new DOMException('Aborted', 'AbortError'))
      }, { once: true })
      controller.enqueue(encode({ type: 'stream_snapshot', assistant_message_id: `${chatId}-live`,
        items: [{ type: 'text', content: `${chatId} attachment ${attachment}` }] }))
      controller.enqueue(encode({ type: 'catch_up_done' }))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  }
  if (/^\/api\/chats\/[^/]+\/stream$/.test(path)) return new Response(null, { status: 204 })
  if (/\/activity$/.test(path)) return json({ events: [], next_before: null })
  if (/\/compact-progress$/.test(path)) return json({ progress: null })
  if (path.startsWith('/api/apps/chat-artifacts/')) return json([])
  if (path === '/api/apps/' && withApp) return json([{ id: 7, slug: 'reader', name: 'Reader', compiled_path: 'app-7', version: 1, updated_at: iso(1000), created_at: iso(2000) }])
  if (path === '/api/projects') return json(projects)
  match = path.match(/^\/api\/projects\/([^/]+)\/(chats|member-chats|artifacts|git-status|collaboration|files)$/)
  if (match) {
    return json({
      chats: chatsOf(match[1]), 'member-chats': [], artifacts: [], files: { entries: [] },
      'git-status': { available: false }, collaboration: { shared: false, confined: false, members: [] },
    }[match[2]])
  }
  if (['/api/apps/', '/api/projects/templates', '/api/shared-apps'].includes(path)) return json([])
  if (path === '/api/notifications/unread-count' || path === '/api/notifications/new-count') return json({ count: 0 })
  if (path === '/api/version') return json({ version: 'test', serving_source: 'platform', frontend_source: 'platform' })
  if (path === '/api/ready') return json({ ready: true, boot_id: 'boot-1' })
  if (path === '/api/owner/walkthrough') return json({ completed: true })
  if (path === '/api/auth/providers/status') return json({ providers: [] })
  if (path === '/api/models') return json({ providers: [], models: [] })
  return json({})
}

localStorage.setItem('token', 'fixture-token')

window.chatOpen = {
  get systemOpened() { return systemOpened },
  streams: () => structuredClone(streams),
  peek() { return requests.slice() },
  take() { return requests.splice(0) },
  loseServer: () => { unreachable = true },
  confirmStop: () => confirmStop?.(),
  releaseStream: () => releaseStream?.(),
}

const [{ queryClient }, { chatMessagesQueryKey, chatQueries }] = await Promise.all([
  import('../../../queryClient.js'), import('../../../hooks/queries.js'),
])
// What another mounted copy of the chat does by reading its latest page, and
// the runtime it reads with it.
window.chatOpen.keepLatestRows = (chatId, count, runtime = {}) => queryClient.setQueryData(chatMessagesQueryKey(chatId), cached => ({
  ...cached, messages: cached.messages.slice(-count), offset: cached.messages.length - count, ...runtime,
}))

// The chat joins a project while the page is open, as the server reports it.
// `onlyChats`: automatic filing refreshes only the rows of the chat list.
window.chatOpen.joinProject = (chatId, projectId, { onlyChats = false } = {}) => {
  const chat = chats.find(row => row.id === chatId)
  chat.project = { id: projectId, name: projectId }
  projectChats.push(chat)
  projects.find(row => row.id === projectId).chats = chatsOf(projectId)
  return queryClient.invalidateQueries(onlyChats ? { queryKey: chatQueries.keys.all } : {})
}

const [{ default: App }, { createRoot }] = await Promise.all([
  import('../../../App.jsx'),
  import('react-dom/client'),
])
createRoot(document.getElementById('root')).render(<App />)
