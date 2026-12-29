// The New project window over an in-page fake backend
// (projectCreateMenuMounted.test.js). Two installed apps both offer a type
// called Website, and one app is not in Projects yet. `window.refuseImport`
// settles a GitHub import; `window.memory` is each choice saved for the
// project made, `window.refuseMemory` keeps it from being saved, and
// `window.notice` is what was said about that. Content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectCreateMenu from '../../components/Projects/ProjectCreateMenu.jsx'
import '../../index.css'

const TEMPLATES = [
  { key: 'blank', name: 'Blank project', description: 'Start with an empty folder.' },
  { key: 'app:1:site', name: 'Website', description: 'A page you can publish.', source_app_id: 1, source_app_name: 'Web Studio' },
  { key: 'app:2:site', name: 'Website', description: 'A shop with a cart.', source_app_id: 2, source_app_name: 'Shopkeeper' },
]
const APPS = [{ id: 1, slug: 'webstudio', name: 'Web Studio' }, { id: 2, slug: 'shopkeeper', name: 'Shopkeeper' }]
window.fetch = async input => new Response(JSON.stringify(String(input?.url || input).includes('/api/apps/') ? APPS : { management: 'linked', artifacts: [], apps: [{ id: 7, name: 'Seed list' }], link: 'https://mobius.test/join/abc' }), { headers: { 'Content-Type': 'application/json' } })

const MADE = { id: 'p', name: 'Garden' }
window.memory = []
const backend = window.fetch
window.fetch = async (input, options) => {
  if (!String(input?.url || input).endsWith('/projects/p/knowledge/general-memory')) return backend(input, options)
  if (window.refuseMemory) return Response.json({ detail: 'Not now.' }, { status: 503 })
  window.memory.push(JSON.parse(options.body).enabled)
  return Response.json({})
}
// As the shell: the project is made, settled, then opened.
const make = async ({ beforeOpen }) => { await beforeOpen(MADE); window.made = true; return MADE }

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <ProjectCreateMenu
      templates={TEMPLATES}
      onCreate={(_template, choices) => make(choices)}
      onImportGithub={choices => choices.repository === 'garden/open' ? make(choices) : new Promise((_, reject) => { window.refuseImport = () => reject(Error('GitHub refused.')) })}
      onImportFiles={make}
      onImportSource={(_source, choices) => make(choices)}
      onNotice={message => { window.notice = message }}
    />
  </QueryClientProvider>,
)
