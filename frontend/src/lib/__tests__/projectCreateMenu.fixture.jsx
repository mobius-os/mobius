// The New project window over an in-page fake backend
// (projectCreateMenuMounted.test.js). Two installed apps both offer a type
// called Website, and one app is not in Projects yet. `window.refuseImport`
// settles a GitHub import; `window.created` is what the last project was made
// or imported with. Content invented.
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

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <ProjectCreateMenu
      templates={TEMPLATES}
      onCreate={async (template, choices) => { window.created = choices; return { id: 'p', name: 'Garden' } }}
      onImportGithub={choices => new Promise((_, reject) => { window.created = choices; window.refuseImport = () => reject(Error('GitHub refused.')) })}
      onImportFiles={async choices => { window.created = choices }}
      onImportSource={async (_source, choices) => { window.created = choices }}
    />
  </QueryClientProvider>,
)
