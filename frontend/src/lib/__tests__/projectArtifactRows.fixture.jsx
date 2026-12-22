// A phone's artifact list in the workspace's own scrolling pane, over an
// in-page fake backend (projectArtifactRowsMounted.test.js): `width` and
// `height` size the pane. `window.opened` and `window.edited` hold what was
// asked for; `window.buildElsewhere()` starts the poster's build as another
// chat would. Content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectArtifacts from '../../components/Projects/ProjectArtifacts.jsx'
import '../../index.css'

const pdf = { builder: 'latex', type_name: 'PDF', preview: 'pdf' }
const RESULTS = [
  { id: 'draft-main', name: 'main', source: 'draft/main.tex', status: 'ok', has_output: true, ...pdf },
  { id: 'final-main', name: 'main', source: 'final/main.tex', status: 'ok', has_output: true, ...pdf },
  { id: 'site', name: 'Site', source: 'index.html', builder: 'website', type_name: 'Website', preview: 'html', status: 'ok', has_output: true },
  { id: 'paper', name: 'Paper', source: 'paper.tex', status: 'error', has_output: false, ...pdf },
]
const json = value => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } })
window.fetch = async input => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname
  if (path.endsWith('/artifacts')) return json(RESULTS)
  return json({ log: 'No such command', truncated: false })
}
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
window.buildElsewhere = () => {
  RESULTS[3] = { ...RESULTS[3], status: 'building' }
  return client.refetchQueries()
}
window.opened = []
window.edited = []

const query = new URLSearchParams(location.search)
createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}>
    <div className="project-workspace--compact" style={{ width: `${query.get('width')}px`, height: `${query.get('height')}px`, display: 'flex', flexDirection: 'column' }}>
      <div className="project-workspace__results">
        <ProjectArtifacts projectId="p" compact onOpen={id => window.opened.push(id)} onEditSource={path => window.edited.push(path)} />
      </div>
    </div>
  </QueryClientProvider>,
)
