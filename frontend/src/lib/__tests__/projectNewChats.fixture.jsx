// A project whose New chat is pressed in Chromium, over an in-page fake server
// (projectNewChatsMounted.test.js). `?as=` is who presses it: owner (the
// project workspace, with its real chats), link (a member
// invited by link) or handle (one invited by @handle, from their own Möbius).
// Creations wait until `window.release()` with `?hold=1`; `window.refuse` is a
// status every creation answers with. An owner's chat loads once
// `window.loadChats()` is called when `window.holdChats` is set, and
// `window.server.sent` has the messages it was sent, `commands` what its
// `/new` or `/clear` asked the shell for. `?old=1` is an owner's Möbius from before
// New chat named its chats. `window.server` holds the chats, starting with
// `window.startWith`; the member's list waits for `window.releaseList()` when
// `window.holdList` is set, and with `window.unreachable` it can't be read, as
// while the owner's Möbius restarts: `window.refresh()` reads it again, as any
// message sent does. `window.leave()` and `window.enter()` close and open
// the project on the same page. All invented.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ChatView from '../../components/ChatView/ChatView.jsx'
import MemberProject from '../../components/Projects/MemberProject.jsx'
import ProjectWorkspace from '../../components/Projects/ProjectWorkspace.jsx'
import { projectQueries } from '../../hooks/queries.js'
import '../../index.css'
import '../../components/Shell/Shell.css'
import '../../components/Shell/workspace.css'
import '../../components/Drawer/Drawer.css'
import '../../components/ChatView/ChatView.css'

// The theme every Möbius page is given.
document.head.insertAdjacentHTML('beforeend', `<style>:root{color-scheme:light;--bg:#fff;--surface:#f6f6f6;--surface-2:#ececec;--text:#1a1a1a;--muted:#6b6b6b;--border:#ddd;--border-light:#e8e8e8;--accent:#3b6fd4;--accent-dim:rgba(59,111,212,.16);--danger:#c33;--font:system-ui}body{background:var(--bg);color:var(--text)}</style>`)

const query = new URLSearchParams(location.search)
const as = query.get('as') || 'owner'
const id = as === 'handle' ? 'remote-garden' : 'garden'
const project = { id, name: 'Garden plan', chats: [] }
const server = window.server = { chats: window.startWith || [], created: [], sent: [], focused: [], opened: [], commands: [] }
const json = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
const gates = []
const lists = []
const loads = []
window.loadingChats = () => loads.length
window.loadChats = () => { window.holdChats = false; while (loads.length) loads.shift()() }
window.releaseList = () => { window.holdList = false; while (lists.length) lists.shift()() }
window.release = () => { while (gates.length) gates.shift()() }

async function create(chatId, title = 'New chat') {
  if (query.get('hold')) await new Promise(done => gates.push(done))
  if (window.refuse) return json({ detail: 'Not now.' }, window.refuse)
  server.created.push(chatId)
  const wanted = query.get('old') ? server.chats.find(chat => !chat.has_messages) : server.chats.find(chat => chat.id === chatId)
  if (wanted) return json(wanted, 201)
  const chat = { id: query.get('old') || !chatId ? `host-${server.chats.length}` : chatId, title, mine: true, author: 'Sam', shared: false, has_messages: false, title_locked: false, updated_at: new Date().toISOString() }
  server.chats.unshift(chat)
  return json(chat, 201)
}

window.fetch = async (input, options = {}) => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname
  const post = options.method === 'POST'
  const body = options.body ? JSON.parse(options.body) : {}
  if (path.endsWith('/model-prefs')) return json({ selected_agent: { provider: 'claude', model: 'claude-opus-5-6' } })
  if (/\/(guest-)?chats$/.test(path)) {
    if (post) return create(body.id, body.title)
    if (window.unreachable) return json({ detail: 'The owner’s Möbius could not be reached.' }, 502)
    if (window.holdList) await new Promise(done => lists.push(done))
    return json([...server.chats])
  }
  if (path.endsWith('/ready')) return json({ ready: true, boot_id: 'one' })
  const [, chatId, part] = path.match(/^\/api\/chats\/([^/]+)(\/.+)?$/) || []
  if (part === '/activity') return json({ events: [] })
  if (part === '/messages' && post) {
    server.sent.push([chatId, body.content])
    server.chats.find(chat => chat.id === chatId).has_messages = true
    return json({ status: 'queued', cid: body.cid, running: true })
  }
  if (chatId && !part) {
    if (window.holdChats) await new Promise(done => loads.push(done))
    return json({ id: chatId, title: 'New chat', messages: [], pending_messages: [], pending_revision: 0, runtime_revision: 1, running: false, total: 0, offset: 0, updated_at: new Date().toISOString() })
  }
  if (path.endsWith('/collaboration')) return json({ role: 'editor', members: [], confined: false })
  if (path.endsWith('/presence')) return json({})
  if (path.endsWith(`/projects/${id}`) || /remote-projects\/garden$/.test(path)) return json(project)
  if (path.endsWith('/history')) return json({ recorded: true, versions: [] })
  return json([])
}

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
window.refresh = () => client.invalidateQueries()
const { api, jsonOrThrow } = await import('../../api/client.js')

const noPins = new Set()
async function leave(chatId) {
  server.chats = server.chats.filter(chat => chat.id !== chatId)
  await client.invalidateQueries({ queryKey: projectQueries.keys.chats(id), exact: true })
}

function Owner() {
  return (
    <ProjectWorkspace
      project={project}
      visible
      onBack={() => {}}
      pinnedChatIds={noPins}
      chatActions={{ onDelete: leave, onRemoveFromProject: leave }}
      onOpenChat={chat => server.opened.push(chat.id)}
      onCreateChat={async (chatId, { title } = {}) => {
        const chat = await jsonOrThrow(await api.projects.createChat(id, { id: chatId, title }))
        client.setQueryData(projectQueries.keys.chats(id), rows => [chat, ...(rows || []).filter(row => row.id !== chat.id)])
        return chat
      }}
      onFocusComposer={chatId => server.focused.push(chatId)}
      renderChat={(chatId, { active, newChat }) => (
        <div className="test-chat" data-id={chatId} data-active={active} data-state={!newChat || newChat.materialized ? 'ready' : newChat.failure || 'creating'} style={{ height: '100%' }}>
          <ChatView chatId={chatId} hidden={!active} newChatSession={newChat} onNewChatSubmit={newChat?.onSubmit} onNewChatRetry={newChat?.onRetry} projectId={id} onNewChatCommand={async request => { server.commands.push(request); return true }} />
        </div>
      )}
    />
  )
}

function Screen() {
  const [open, setOpen] = useState(true)
  window.leave = () => setOpen(false)
  window.enter = () => setOpen(true)
  if (!open) return null
  return as === 'owner' ? <Owner /> : <MemberProject projectId={id} visible onBack={() => {}} />
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}>
    <div style={{ width: '100vw', height: '100vh', display: 'flex', '--shell-tabstrip-height': '40px' }}>
      <Screen />
    </div>
  </QueryClientProvider>,
)
