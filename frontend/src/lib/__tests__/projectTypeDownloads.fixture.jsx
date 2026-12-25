// The New project window on a Möbius without LaTeX or Web Studio, over an
// in-page fake backend (projectTypeDownloadsMounted.test.js). `window.server`
// holds what is installed and allowed; `failInstall`, `loseInstallAnswer`,
// `holdInstall`, `failConsent` and `failTemplates` shape the next answers, and
// `window.refreshApps` is the shell hearing of an install. Content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectCreateMenu from '../../components/Projects/ProjectCreateMenu.jsx'
import { appQueries, projectQueries } from '../../hooks/queries.js'
import '../../index.css'

const PACKAGES = {
  latex: { id: 7, slug: 'latex', name: 'LaTeX', type: { key: 'latex:document', name: 'LaTeX document', kind: 'latex', description: 'Compile a PDF.' } },
  webstudio: { id: 8, slug: 'webstudio', name: 'Web Studio', type: { key: 'webstudio:website', name: 'Website', kind: 'web', description: 'A previewable website.' } },
}
const CORE = [
  { key: 'blank', name: 'Blank project', description: 'Start with an empty folder.', source_app_id: null },
  { key: 'app', name: 'App project', kind: 'mini-app', description: 'Build an app.', source_app_id: null },
]
const query = new URLSearchParams(window.location.search)
const server = window.server = {
  installed: new Set((query.get('installed') || '').split(',').filter(Boolean)),
  allowed: new Set((query.get('allowed') || '').split(',').filter(Boolean)),
  failInstall: null, loseInstallAnswer: false, holdInstall: null, failConsent: false, failTemplates: false, installs: [], created: [],
}
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const byId = id => Object.keys(PACKAGES).find(key => String(PACKAGES[key].id) === String(id))

window.fetch = async (input, init = {}) => {
  const path = String(input?.url || input).replace(/^.*\/api/, '').replace(/\?.*$/, '')
  if (path === '/projects/templates') {
    if (server.failTemplates) return json({ detail: 'Unavailable' }, 503)
    return json([...CORE, ...[...server.installed].filter(key => server.allowed.has(key))
      .map(key => ({ ...PACKAGES[key].type, source_app_id: PACKAGES[key].id, source_app_name: PACKAGES[key].name }))])
  }
  if (path === '/apps/install') {
    const key = /app-(\w+)\//.exec(JSON.parse(init.body).manifest_url)[1]
    server.installs.push(key)
    await server.holdInstall
    if (server.failInstall === 'offline') throw new TypeError('Failed to fetch')
    if (server.failInstall) return json({ detail: server.failInstall }, 502)
    server.installed.add(key)
    if (server.loseInstallAnswer) throw new TypeError('Failed to fetch')
    return json(PACKAGES[key], 201)
  }
  const consent = /^\/apps\/(\d+)\/consent$/.exec(path)
  if (consent) {
    const key = byId(consent[1])
    if (init.method === 'POST') { server.allowed.add(key); return json({ status: 'accepted' }) }
    if (server.failConsent) return json({ detail: 'Unavailable' }, 503)
    if (server.allowed.has(key)) return json({ status: 'accepted' })
    return json({ status: 'required', app_id: PACKAGES[key].id, app_name: PACKAGES[key].name, digest: 'd', baseline: 'Only allow apps you trust.', rows: [{ id: 'project_builders', title: 'Run builder scripts', text: 'Runs scripts.', critical: true }] })
  }
  if (path === '/apps/') return json([...server.installed].map(key => PACKAGES[key]))
  return json({})
}

function Page() {
  const templates = projectQueries.templates.useQuery().data
  return templates ? <ProjectCreateMenu templates={templates} onCreate={async (template, { name }) => { server.created.push([template.key, name]) }} onImportGithub={async () => {}} /> : <p>Loading</p>
}

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
window.refreshApps = () => appQueries.list.invalidate(queryClient)
createRoot(document.getElementById('root')).render(<QueryClientProvider client={queryClient}><Page /></QueryClientProvider>)
