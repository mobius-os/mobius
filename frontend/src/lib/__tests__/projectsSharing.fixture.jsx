// The Projects page of someone with no projects of their own over an in-page
// fake backend (projectsSharingMounted.test.js): two projects others shared
// with her, one of which she was removed from. `window.requests` lists what
// changed anything. Content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectsDirectory from '../../components/Projects/ProjectsDirectory.jsx'
import '../../index.css'

let shared = [
  { id: 'inv-1', from_handle: 'ana', project_name: 'Garden', role: 'maintainer', status: 'accepted', remote_project: true, access_expired: false },
  { id: 'inv-2', from_handle: 'ana', project_name: 'Kitchen', role: 'maintainer', status: 'accepted', remote_project: true, access_expired: true },
]
window.requests = []
window.opened = []
window.fetch = async (input, init = {}) => {
  const path = new URL(String(input?.url || input), location.href).pathname
  const method = init.method || 'GET'
  if (method !== 'GET') window.requests.push(`${method} ${path}`)
  if (method === 'DELETE') {
    shared = shared.filter(row => !path.endsWith(row.id))
    return new Response(null, { status: 204 })
  }
  if (path.endsWith('/project-invites')) return Response.json(shared)
  if (path.endsWith('/identity')) return Response.json({ account_mode: 'signed_out', account_unavailable: false, profile: null, deployments: [{ id: 'd1', name: 'Home', status: 'running', url: 'https://home.test', current: true }] })
  return Response.json([])
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <ProjectsDirectory
      projects={[]}
      templates={[{ key: 'blank', name: 'Blank project', description: 'Start with an empty folder.' }]}
      status="ready"
      onCreate={async template => { window.opened.push(`created ${template.key}`) }}
      onOpenAccount={() => window.opened.push('account')}
      onOpenRemote={() => {}}
    />
  </QueryClientProvider>,
)
