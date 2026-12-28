// The Projects page of someone with no projects of their own over an in-page
// fake backend (projectsSharingMounted.test.js): two projects others shared
// with her, one of which she was removed from. `?removed=1`: Ana has just
// removed her from the other too, which her list learns only by opening it;
// `offline`: Ana's Möbius can't be reached. `?withdrawn=1`: Ana takes back a
// waiting invitation just as she answers it.
// `window.requests` lists what changed anything. Content invented.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import ProjectsDirectory from '../../components/Projects/ProjectsDirectory.jsx'
import RemoteProject from '../../components/Projects/RemoteProject.jsx'
import { remoteProjectId } from '../../api/client.js'
import { receivedInvitesQuery } from '../../lib/receivedProjectInvites.js'
import '../../index.css'
import '../../components/Shell/Shell.css'

let shared = [
  { id: 'inv-1', from_handle: 'ana', project_name: 'Garden', role: 'maintainer', status: 'accepted', remote_project: true, access_expired: false },
  { id: 'inv-2', from_handle: 'ana', project_name: 'Kitchen', role: 'maintainer', status: 'accepted', remote_project: true, access_expired: true },
]
if (new URLSearchParams(location.search).get('withdrawn')) {
  shared.push({ id: 'inv-3', from_handle: 'ana', project_name: 'Orchard', role: 'maintainer', status: 'pending', remote_project: true })
}
const removed = new URLSearchParams(location.search).get('removed')
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
window.requests = []
window.opened = []
window.fetch = async (input, init = {}) => {
  const path = new URL(String(input?.url || input), location.href).pathname
  const method = init.method || 'GET'
  // Once she has left a project, her list takes a moment to answer without it.
  if (path.endsWith('/project-invites') && window.requests.some(request => request.startsWith('DELETE'))) {
    await new Promise(done => setTimeout(done, 300))
  }
  if (method !== 'GET') window.requests.push(`${method} ${path}`)
  if (method === 'DELETE') {
    shared = shared.filter(row => !path.endsWith(row.id))
    return new Response(null, { status: 204 })
  }
  if (path.endsWith('/inv-3/decline')) {
    shared = shared.filter(row => row.id !== 'inv-3')
    return Response.json({ detail: 'Invitation not found.' }, { status: 404 })
  }
  if (path.endsWith('/project-invites')) return Response.json(shared)
  if (removed === 'offline' && path.includes('/remote-projects/inv-1')) return Response.json({ detail: 'Couldn’t reach @ana’s Möbius. Try again soon.' }, { status: 502 })
  if (removed && path.includes('/remote-projects/inv-1')) {
    shared = shared.map(row => (row.id === 'inv-1' ? { ...row, access_expired: true } : row))
    // Her Möbius tells its open screens (project_invites_changed).
    void client.invalidateQueries({ queryKey: receivedInvitesQuery.queryKey })
    return Response.json({ detail: 'Your access to this project ended. Ask @ana to invite you again.' }, { status: 403 })
  }
  if (path.endsWith('/identity')) return Response.json({ account_mode: 'signed_out', account_unavailable: false, profile: null, deployments: [{ id: 'd1', name: 'Home', status: 'running', url: 'https://home.test', current: true }] })
  return Response.json([])
}

// The Projects list and the project opened from it, as the shell shows them.
function Projects() {
  const [openId, setOpenId] = useState(null)
  const invites = useQuery(receivedInvitesQuery)
  const open = invites.data?.find(row => row.id === openId)
  if (open) return (
    <div className="shell__view shell__project-view shell__view--active">
      <RemoteProject projectId={remoteProjectId(open.id)} invite={open} visible onBack={() => setOpenId(null)} />
    </div>
  )
  return (
    <ProjectsDirectory
      projects={[]}
      templates={[{ key: 'blank', name: 'Blank project', description: 'Start with an empty folder.' }]}
      status="ready"
      onCreate={async template => { window.opened.push(`created ${template.key}`) }}
      onOpenAccount={() => window.opened.push('account')}
      onOpenRemote={row => setOpenId(row.id)}
    />
  )
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}>
    <Projects />
  </QueryClientProvider>,
)
