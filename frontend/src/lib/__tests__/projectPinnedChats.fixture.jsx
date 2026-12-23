// A project's sidebar with pins that move its chats, over an in-page fake
// backend (projectPinnedChatsMounted.test.js). `?pinned=` lists the pinned
// ids and `?collapsed=` the collapsed date groups. A pin shows at once, or
// with `?late=1` when `window.arrive()` is called, as a chat older than the
// shell's loaded list does. Content invented.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectWorkspace from '../../components/Projects/ProjectWorkspace.jsx'
import '../../index.css'
import '../../components/Drawer/Drawer.css'

const query = new URLSearchParams(location.search)
const list = name => (query.get(name) || '').split(',').filter(Boolean)
localStorage.setItem('mobius:project:chats-collapsed-groups:v1', list('collapsed').join(','))
const daysAgo = days => new Date(Date.now() - days * 86400000).toISOString()
const project = {
  id: 'p', name: 'Research notes', project_type: 'blank',
  chats: [['plan', 'Plan', 0], ['sources', 'Sources', 0], ['outline', 'Outline', 30]]
    .map(([id, title, days]) => ({ id, title, has_messages: true, activity_at: daysAgo(days) })),
}
window.fetch = async input => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname
  return new Response(JSON.stringify(path.endsWith('/chats') ? project.chats : []), { headers: { 'Content-Type': 'application/json' } })
}

function Host() {
  const [pinned, setPinned] = useState(() => new Set(list('pinned')))
  const chatActions = {
    onPin(id, on) {
      const move = () => setPinned(current => new Set(on ? [...current, id] : [...current].filter(other => other !== id)))
      if (query.get('late')) window.arrive = () => flushSync(move)
      else move()
    },
    onSetArchived() {}, onRename() {}, onDelete() {},
  }
  return (
    <div style={{ width: 1000, height: 700, display: 'flex' }}>
      <ProjectWorkspace project={project} pinnedChatIds={pinned} chatActions={chatActions}
        onCreateChat={() => {}} onDelete={() => {}} onOpenChat={() => {}} onRename={() => {}} />
    </div>
  )
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><Host /></QueryClientProvider>,
)
