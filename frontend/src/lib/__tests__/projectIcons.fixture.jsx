// Project icons on the surfaces that put them over something other than the
// page (projectIconsMounted.test.js), over an in-page fake backend. `surface`
// picks the Projects list, the search window or the sidebar's project label.
// Atlas Guide is linked to an app whose icon does not load here, so it shows
// the app's initials. Content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectsDirectory from '../../components/Projects/ProjectsDirectory.jsx'
import ProjectIdentityIcon from '../../components/Projects/ProjectIdentityIcon.jsx'
import GlobalSearch from '../../components/GlobalSearch/GlobalSearch.jsx'
import '../../index.css'
import '../../components/Drawer/Drawer.css'

// The stock palettes (backend app/theme.py).
const STOCK = {
  dark: '--bg: #000000; --surface: #171717; --surface-2: #212121; --border: #2a2a2a; --border-light: #1f1f1f; --text: #f5f5f5; --muted: #a8a8a8; --accent: #8b6cf7; --accent-fg: #ffffff; --danger: #f87171;',
  light: '--bg: #ffffff; --surface: #f6f5f3; --surface-2: #e8e6e2; --border: #d4d1cc; --border-light: #e8e6e2; --text: #1c1b1a; --muted: #6b6864; --accent: #8b6cf7; --accent-fg: #ffffff; --danger: #ef4444;',
}
const query = new URLSearchParams(location.search)
document.documentElement.style.cssText = STOCK[query.get('theme') || 'dark']

const APPS = [{ id: 7, name: 'Atlas Guide', slug: 'atlas-guide', icon_url: '/no-such-icon.png' }]
const linked = { kind: 'app', id: '7', management: 'linked' }
const when = '2026-12-20T10:00:00Z'
const PROJECTS = [
  { id: 'a', name: 'Atlas Guide', color: '#8b5cf6', template: { kind: 'mini-app', name: 'App', imported_from: linked } },
  { id: 'b', name: 'Atlas field notes', template: { kind: 'latex', name: 'LaTeX document' } },
  { id: 'c', name: 'Atlas landing page', color: '#16a34a', template: { kind: 'web', name: 'Website' } },
].map(project => ({ chats: [], created_at: when, updated_at: when, project_type: project.template.kind, ...project }))

const json = value => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } })
window.fetch = async input => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname
  if (/\/api\/apps\/?$/.test(path)) return json(APPS)
  if (/\/api\/projects\/?$/.test(path)) return json(PROJECTS)
  return json([])
}
const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
client.setQueryData(['apps'], APPS)

const surfaces = {
  list: () => <div style={{ height: '100vh', display: 'flex' }}>
    <ProjectsDirectory projects={PROJECTS} templates={[]} status="ready" onColor={() => {}} onRename={() => {}} onDelete={() => {}} />
  </div>,
  search: () => <GlobalSearch onClose={() => {}} />,
  // The label's own markup, as DrawerRow draws it.
  label: () => <div style={{ display: 'grid', justifyItems: 'start', gap: 12, padding: 20 }}>
    {PROJECTS.map(project => (
      <button key={project.id} type="button" className="drawer__project-chip" style={{ maxWidth: 90 }}>
        <ProjectIdentityIcon project={project} size={16} />
        <span>{project.name}</span>
      </button>
    ))}
  </div>,
}
const Surface = surfaces[query.get('surface')]
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><main><Surface /></main></QueryClientProvider>)
