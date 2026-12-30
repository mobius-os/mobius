// The Projects pages whose buttons ask the server for something, over an
// in-page fake backend (projectActionErrorsMounted.test.js). `?show=` picks the
// page. Everything loads; set `window.broken` to 'offline' or a status and every
// request after that fails that way. All content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import ProjectCopyImport from '../../components/Projects/ProjectCopyImport.jsx'
import ProjectCopyPage from '../../components/Projects/ProjectCopyPage.jsx'
import ProjectCopyPanel from '../../components/Projects/ProjectCopyPanel.jsx'
import ProjectCreateMenu from '../../components/Projects/ProjectCreateMenu.jsx'
import ProjectGitPanel from '../../components/Projects/ProjectGitPanel.jsx'
import '../../index.css'

const query = new URLSearchParams(location.search)
const show = query.get('show')
window.broken = query.get('broken')
const copy = { name: 'Garden', digest: 'd1', total_bytes: 20, files: [{ path: 'plan.md', size: 20, selected: true }] }
window.fetch = async input => {
  const path = new URL(String(input?.url || input), location.href).pathname
  if (window.broken === 'offline') throw new TypeError('Failed to fetch')
  if (window.broken) return new Response('<html>', { status: Number(window.broken) })
  if (path.endsWith('/shares')) return Response.json([])
  if (path.endsWith('/remote')) return Response.json({ connected: true, github_connected: true, repository: 'ana/garden', branch: 'main', web_url: 'https://github.com/ana/garden' })
  if (path.endsWith('/import-sources')) return Response.json({ management: 'linked', artifacts: [], apps: [] })
  if (path.includes('/project-copies/')) return Response.json(copy)
  return Response.json({})
}
if (show === 'link') location.hash = 'a-copy-link'

const project = { id: 'garden', name: 'Garden' }
const screens = {
  git: () => <ProjectGitPanel project={project} />,
  copy: () => <ProjectCopyPanel project={project} />,
  save: () => <ProjectCopyImport url="https://ana.example/project-copy#link" onImported={() => {}} onClose={() => {}} />,
  link: () => <ProjectCopyPage />,
  new: () => <ProjectCreateMenu templates={[{ key: 'blank', name: 'Blank project', description: 'Start with an empty folder.' }]}
    onCreate={async () => jsonOrThrow(await api.projects.create({ name: 'Garden' }), 'Project creation failed:')} onImportSource={async () => {}} />,
}
const Screen = screens[show]

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><main><Screen /></main></QueryClientProvider>,
)
